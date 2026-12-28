"""The runtime's autonomy steps (roadmap v0.11 §3): reconcile, exits, entries.

The cycle order is reconcile → settlements → held_refresh → review → exits →
scan → entries:
exits run before entries, so a cycle that fails halfway has reduced exposure,
not added to it. The runtime computes no risk of its own. It selects and ranks;
prepare_order and commit_prepared apply every limit, and the quotas here are
re-counted inside the commit transaction."""

from __future__ import annotations

import json
import sqlite3
import time
from collections.abc import Callable
from dataclasses import asdict, dataclass, field
from typing import Any

from ..db import now_sec, start_of_utc_day
from ..db.repo import audit, find_open_position, get_open_positions, realized_pnl_today
from ..ops import clock
from ..polymarket.fresh import fresh_market, fresh_markets
from ..polymarket.normalize import market_probability
from ..polymarket.public import fetch_order_book
from ..polymarket.types import PmMarket
from ..research.busy import BUSY, Patience, ProviderBusy
from ..research.eligibility import ALLOWED
from ..risk.circuit_breaker import check_circuit_breaker
from ..risk.mandate import kill_switch_on
from ..trading.ledger import atomic, current_epoch_id
from ..trading.orders import (
    CommitRefusedError,
    OrderOutcome,
    OrderRejectedError,
    OrderRequest,
    OrderUnknownError,
    ReadFailedError,
    SizeChangedError,
    commit_prepared,
    prepare_order,
)
from ..utils.bot_config import bool_setting, num_setting
from ..utils.network import NO_ANSWER, TRIES, read_patiently
from .epochs import start_problem, sync_epoch
from .fill_check import check_fills
from .reconcile import ReconcileResult, find_anomalies, reconcile

# Counted toward the entry quotas (§6.1); the rest never use quota.
QUOTA_STATUSES = ("filled", "partial", "pending")
# Commit refusals that say nothing about the report: it is tried again next cycle,
# at most MAX_TRIES times in all (roadmap v0.11.1 §6.2).
RETRYABLE = ("stale_prepare", "settings_changed", "lock_busy", "db_busy")
MAX_TRIES = 3
# Review actions recorded as a skipped exit decision on a runtime position.
RECORDED_SKIPS = (
    "REASSESS",
    "WATCH",
    "NO EXIT LIQUIDITY",
    "RESEARCH",
    "REFRESH",
    "UNKNOWN",
)
# Review actions that mean no usable view of the position: it is unreviewed, or,
# once its result may be public, held to resolution (roadmap v0.11.1 §5.2).
NO_VIEW = ("RESEARCH", "REFRESH", "UNKNOWN")
UNREVIEWED_LIMIT = 86_400  # seconds; past it nothing new is opened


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
    # Why a held market could not be researched this cycle, by market id.
    refresh_problems: dict[str, str] = field(default_factory=dict)
    # Seconds the exchange's clock is ahead of this one; None: not read.
    clock_skew: float | None = None
    # What this cycle knows about a busy LLM provider: held refresh and scan share it.
    patience: Patience = field(default_factory=lambda: Patience())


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


# Writes a final entry's DECISION event and returns its id.
Recorder = Callable[[sqlite3.Connection], int | None]


def _decision_hook(
    base: dict[str, Any], p: Any, record: Recorder | None = None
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
            decision_event_id=record(db) if record else None,
            epoch_id=current_epoch_id(db),
        )

    return hook


@dataclass(frozen=True)
class Refusal:
    """Why an order was not placed. `kind` says what it means for the report
    (roadmap v0.11.1 §6.2): final uses it up, retryable is tried again next
    cycle, blocked is about the account and not the report. `again`: a second
    look at the market now, in this cycle, may settle it."""

    reason: str
    kind: str = "final"  # final | retryable | blocked
    again: bool = False


def _attempt(
    db: sqlite3.Connection,
    req: OrderRequest,
    base: dict[str, Any],
    recheck: Callable[[sqlite3.Connection], str | None] | None = None,
    *,
    whole: bool = False,
    record: Recorder | None = None,
) -> tuple[str, Refusal | None]:
    """Prepare and commit one runtime order, with its decision in the commit TX.
    With `whole`, a book that no longer fills all of it is a refusal.

    Only refusals are caught. A commit that fails after its TX began, an order
    whose fate is unknown, a database error or a bug fails the step (§6.1)."""
    try:
        p = prepare_order(db, req)
        if whole and p.est.fillable_shares + 0.01 < req.shares:
            return "rejected", Refusal(
                f"the book now holds {p.est.fillable_shares:g} of {req.shares:g} shares within ${p.bound:.3f}",
                "retryable",
                again=True,
            )
        out = commit_prepared(
            db, p, recheck=recheck, on_commit=_decision_hook(base, p, record)
        )
        return decision_status(out), None
    except CommitRefusedError as e:
        if e.code == "kill_switch":
            return "blocked", Refusal(str(e), "blocked")
        kind = "retryable" if e.code in RETRYABLE else "final"
        return "rejected", Refusal(str(e), kind, again=e.code == "stale_prepare")
    except OrderUnknownError:
        raise  # it may have gone through: the step fails, nothing is refused
    except OrderRejectedError as e:
        if req.action == "buy" and kill_switch_on():
            return "blocked", Refusal(str(e), "blocked")  # `kill` came mid-step
        if isinstance(e, ReadFailedError | SizeChangedError):
            return "rejected", Refusal(
                str(e), "retryable", again=isinstance(e, SizeChangedError)
            )
        return "rejected", Refusal(str(e))
    except sqlite3.IntegrityError as e:
        # The decision's unique index: another decision for the same report or
        # verdict committed first. The TX rolled back as a whole.
        return "duplicate", Refusal(str(e))


def _record_refusal(
    db: sqlite3.Connection,
    base: dict[str, Any],
    shares: float | None,
    r: Refusal,
    record: Recorder | None = None,
) -> None:
    """The refusal's decision, in its own TX. The last try of a report is final."""
    retryable = r.kind == "retryable"
    if base["kind"] == "entry" and retryable:
        tries = db.execute(
            "SELECT COUNT(*) FROM autonomy_decisions WHERE kind = 'entry' AND market_id = ? AND report_id = ? AND retryable = 1",
            (base["market_id"], base["report_id"]),
        ).fetchone()[0]
        retryable = tries + 1 < MAX_TRIES
    final = not retryable and r.kind != "blocked"
    with atomic(db):
        insert_decision(
            db,
            **base,
            shares=shares,
            status="skipped" if r.kind == "blocked" else "rejected",
            reason=r.reason[:300],
            blocked=int(r.kind == "blocked"),
            retryable=int(retryable),
            decision_event_id=record(db) if record and final else None,
            epoch_id=current_epoch_id(db),
        )


def _sell(db: sqlite3.Connection, req: OrderRequest, base: dict[str, Any]) -> str:
    """One runtime exit; a prepare that got too old is prepared once more."""
    status, refusal = _attempt(db, req, base)
    if refusal is not None and refusal.again:
        status, refusal = _attempt(db, req, base)
    if refusal is not None and status != "duplicate":
        _record_refusal(db, base, req.shares, refusal)
    return status


# --- step 0: reconcile -----------------------------------------------------------


def clock_problem(ctx: Cycle) -> str | None:
    s = ctx.clock_skew
    if s is None or abs(s) <= clock.MAX_SKEW:
        return None
    return f"this machine's clock is {abs(s):.0f} s {'behind' if s > 0 else 'ahead of'} the exchange's"


def step_reconcile(db: sqlite3.Connection) -> dict[str, int]:
    ctx = current()
    ctx.reconcile_failed = True  # until it finishes
    ctx.epoch_id = sync_epoch(db)
    r = reconcile(db)
    ctx.reconcile, ctx.reconcile_failed = r, False
    out: dict[str, Any] = {"repaired": r.repaired, "anomalies": len(r.anomalies)}
    warnings = []
    if waits := start_problem(db):
        warnings.append(f"the evidence epoch has not started: {waits}")
    if r.anomalies:
        warnings.append(f"{len(r.anomalies)} anomaly(ies): {r.anomalies[0].detail}")
    if autonomy_on():
        try:
            ctx.clock_skew, retries = read_patiently(clock.skew)
            if retries:
                out["network_retries"] = retries
        except Exception as e:  # noqa: BLE001 — the order path has checks of its own
            tries = f", {TRIES} tries" if isinstance(e, NO_ANSWER) else ""
            warnings.append(
                f"the exchange's clock was not read ({type(e).__name__}{tries})"
            )
            out["clock_unread"] = 1  # ops.notify tells when this lasts
        if why := clock_problem(ctx):
            warnings.append(why)
    if warnings:
        out["warning"] = "; ".join(warnings)
    return out


# --- held positions: research, and what could not be reviewed --------------------


def _held_queue(
    db: sqlite3.Connection, market: PmMarket
) -> tuple[int, float, str] | None:
    """Whether a held market needs research, as a sort key: no report or a large
    move first, then a report too old even for an exit; largest move first."""
    from ..research import exit_stale_reason, latest_report, price_move_reason

    report, prob = latest_report(db, market.id), market_probability(market)
    if report is None:
        return 0, float("-inf"), "no report"
    move = (
        abs(prob - report.market_prob_at)
        if prob is not None and report.market_prob_at is not None
        else 0.0
    )
    if why := price_move_reason(report, prob):
        return 0, -move, why
    why = exit_stale_reason(report, prob)
    return (1, -move, why) if why else None


def step_held_refresh(db: sqlite3.Connection) -> dict[str, int]:
    """Research what the runtime holds before it is reviewed (§5.1): normal runs,
    with no A/B shadow, inside the LLM-call and web-search caps and a daily cap of
    their own. research.daily_limit is the scan's: it could use up the day before a
    held position moved. Set to 0 it still means no research at all."""
    from .. import research
    from ..research.account import account_problem
    from ..research.eligibility import market_timing
    from ..research.roles import (
        affordable_runs,
        record_blocked,
        record_not_started,
        research_mode,
    )

    ctx = current()
    counts: dict[str, Any] = {
        "needed": 0,
        "refreshed": 0,
        "failed": 0,
        "not_started": 0,
    }
    held = {
        p["market_id"] for p in get_open_positions(db, True) if p["source"] == "runtime"
    }
    fetched = fresh_markets(sorted(held))
    queue = []
    for m in fetched.markets.values():
        if m.id in held and market_timing(m).research_allowed:
            key = _held_queue(db, m)
            if key:
                queue.append((key, m))
    queue.sort(key=lambda x: x[0][:2])
    counts["needed"] = len(queue)
    cap = int(num_setting("autonomy.max_held_refreshes_per_day"))
    provider: Any = None
    stopped: str | None = None
    for (_, _, why), m in queue:
        used = db.execute(
            "SELECT COUNT(*) FROM audit_log WHERE type = 'HELD_REFRESH' AND timestamp >= ?",
            (start_of_utc_day(),),
        ).fetchone()[0]
        if stopped is None and used >= cap:
            stopped = f"autonomy.max_held_refreshes_per_day ({cap}) reached"
        if stopped is None and num_setting("research.daily_limit") <= 0:
            stopped = "research.daily_limit is 0"
        if stopped is None:
            try:
                if provider is None:
                    provider = research.create_research_provider()
                    provider.patience = ctx.patience
                    if preflight := getattr(provider, "preflight", None):
                        preflight()
                room, no_room = affordable_runs(db, provider, research_mode(), 1)
                if not room:
                    stopped = no_room
            except sqlite3.Error:
                raise
            except Exception as e:  # noqa: BLE001 — no research, whatever the reason
                stopped = (
                    BUSY
                    if isinstance(e, ProviderBusy)
                    else account_problem(e) or f"{type(e).__name__}: {e}"
                )
        if stopped is None and ctx.patience.gave_up:
            stopped = BUSY
        counts["not_started"] += stopped == BUSY
        if stopped is not None:
            ctx.refresh_problems[m.id] = stopped
            continue
        # Counted before it runs: a run that fails has used its place too.
        audit(db, "HELD_REFRESH", m.id, {"reason": why})
        try:
            report = research.run_and_store(
                db, m, provider, market_probability(m), purpose=research.HELD_REFRESH
            )
        except sqlite3.Error:
            raise
        except Exception as e:  # noqa: BLE001 — recorded by run_and_store
            counts["failed"] += 1
            ctx.refresh_problems[m.id] = f"research failed: {e}"[:200]
            if blocked := account_problem(e):
                record_blocked(db, provider, blocked)
                stopped = f"research blocked: {blocked}"
            continue
        counts["refreshed"] += 1
        now, _ = fresh_market(m.id)
        if now is not None:
            research.record_quote_after(db, report.id, market_probability(now))
    if counts["not_started"] and provider is not None:
        record_not_started(db, provider, counts["not_started"])
    if ctx.refresh_problems:
        n = len(ctx.refresh_problems)
        first = next(iter(ctx.refresh_problems.values()))
        counts["warning"] = f"{n} held market(s) not researched: {first}"
    return counts


@dataclass
class Unreviewed:
    position_id: int
    name: str
    since: int
    reason: str


_UNREVIEWED = "paper_unreviewed"  # meta key: a JSON list of Unreviewed


def unreviewed(db: sqlite3.Connection) -> list[Unreviewed]:
    """Open runtime positions the last review had no usable view of, oldest first."""
    r = db.execute("SELECT value FROM meta WHERE key = ?", (_UNREVIEWED,)).fetchone()
    open_ = {p["id"] for p in get_open_positions(db, True)}
    rows = [Unreviewed(**u) for u in json.loads(r[0])] if r else []
    return sorted(
        (u for u in rows if u.position_id in open_), key=lambda u: (u.since, u.name)
    )


def _no_view(row: Any) -> str | None:
    """`held` for a position kept to resolution, `unreviewed` for one that should
    have a view and has none, else None."""
    if row.action not in NO_VIEW:
        return None
    timing = getattr(row, "timing", None)
    return "held" if timing is not None and timing not in ALLOWED else "unreviewed"


def record_unreviewed(db: sqlite3.Connection, ctx: Cycle) -> None:
    """Keep since when each runtime position has gone without a usable view."""
    known = {u.position_id: u.since for u in unreviewed(db)}
    runtime = {
        p["id"] for p in get_open_positions(db, True) if p["source"] == "runtime"
    }
    rows = [
        Unreviewed(
            r.position_id,
            r.slug or r.market_id,
            known.get(r.position_id, now_sec()),
            ctx.refresh_problems.get(r.market_id) or r.reason,
        )
        for r in ctx.review_rows
        if r.position_id in runtime and _no_view(r) == "unreviewed"
    ]
    db.execute(
        "INSERT OR REPLACE INTO meta (key, value) VALUES (?, ?)",
        (_UNREVIEWED, json.dumps([asdict(u) for u in rows])),
    )


# --- step 3: exits ---------------------------------------------------------------


def _skip_reason(ctx: Cycle, row: Any) -> str:
    view = _no_view(row)
    if view == "held":
        return f"hold to resolution: {row.timing_reason or row.timing}"[:300]
    if view == "unreviewed":
        why = ctx.refresh_problems.get(row.market_id) or row.reason
        return f"unreviewed ({row.action}): {why}"[:300]
    return str(row.action)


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
                        reason=_skip_reason(ctx, row),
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
        status = _sell(db, req, base)
        counts["exits" if status in ("filled", "partial") else "rejected"] += 1
    check_fills(db, ctx.run_id, "exit")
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
    if why := clock_problem(ctx):
        return why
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
    old = [u for u in unreviewed(db) if now_sec() - u.since > UNREVIEWED_LIMIT]
    if old:
        return (
            f"{old[0].name} unreviewed for {(now_sec() - old[0].since) / 3600:.0f} h"
            f" ({old[0].reason})"
        )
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
    read_error: str | None = None
    observed_by: int = 0  # the market's quote was in hand by then


def _decide(
    db: sqlite3.Connection, market: PmMarket, report: Any, bankroll: float
) -> Candidate:
    """Size one market on its books as they are now, exactly as analyze would."""
    from ..history.snapshots import fetch_books
    from ..trading.ai_policy import adaptive_kelly

    observed_by = now_sec()
    fetched = fetch_books(market, fetch_order_book)
    errors = [f"{side}: {f.error}" for side, f in fetched.items() if f.book is None]
    return Candidate(
        market,
        report,
        fetched,
        adaptive_kelly(market, report, bankroll, fetched),
        f"order book unavailable ({'; '.join(errors)})" if errors else None,
        observed_by,
    )


def _candidates(
    db: sqlite3.Connection, ctx: Cycle, bankroll: float
) -> tuple[list[Candidate], int, int]:
    """This cycle's scan rows with a valid non-shadow report and no open paper
    position in the market. Returns the candidates, how many were tried and how
    many could not be read."""
    from ..research import cache_stale_reason, latest_report
    from ..trading.ai_policy import adaptive_kelly

    s = ctx.scan
    if s is None:
        return [], 0, 0
    held = {p["market_id"] for p in get_open_positions(db, True)}
    out: list[Candidate] = []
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
        if row.market_id in now.markets:
            out.append(_decide(db, m, report, bankroll))
        else:
            out.append(
                Candidate(
                    m,
                    report,
                    {},
                    adaptive_kelly(m, report, bankroll, {}),
                    f"market not read again ({now.error or 'not returned'})",
                )
            )
    out.sort(key=lambda c: -(c.kelly.executable_edge if c.kelly.shares > 0 else -1))
    return out, len(out), sum(1 for c in out if c.read_error)


def _entry_base(ctx: Cycle, c: Candidate) -> dict[str, Any]:
    k = c.kelly
    books_at = [f.fetched_at for f in c.fetched.values() if f.book is not None]
    return {
        "run_id": ctx.run_id,
        "kind": "entry",
        "market_id": c.market.id,
        "report_id": c.report.id,
        "side": k.side,
        "net_edge": k.executable_edge if k.shares > 0 else None,
        "model_prob": c.report.probability_yes,
        "market_prob": market_probability(c.market),
        "decision_vwap": k.entry_price if k.pricing_source == "clob" else None,
        "decision_book_at": min(books_at) if books_at else None,
    }


def _decision_recorder(
    db: sqlite3.Connection, c: Candidate
) -> Callable[[sqlite3.Connection], int | None]:
    """Build this candidate's decision now, on the state it was made in, and return
    what writes it: the DECISION event and book snapshot of `analyze`, with
    source `runtime` and no shadow position. Called only once the decision is
    final. Best effort: a decision that cannot be recorded stops nothing."""
    from ..commands.analyze import build_decision, record_decision_event
    from ..history.store import history_enabled
    from ..research.eligibility import market_timing
    from ..trading.bankroll import get_bankroll

    if not history_enabled():
        return lambda _db: None
    data = build_decision(
        db,
        c.market,
        c.report,
        c.fetched,
        paper=True,
        bankroll=get_bankroll(db, True),
        timing=market_timing(c.market, c.observed_by).to_dict(),
        kelly=c.kelly,
    )
    decision_at = now_sec()

    def write(conn: sqlite3.Connection) -> int | None:
        event_id, _, _ = record_decision_event(
            conn,
            data,
            c.fetched,
            source="runtime",
            paper=True,
            observed_by=c.observed_by,
            decision_at=decision_at,
        )
        return event_id

    return write


def _not_worth_it(k: Any) -> str | None:
    """Why this sizing opens nothing: Kelly gives nothing, or the edge is thin."""
    if k.shares <= 0:
        return k.skipped_reason or "Kelly sized 0 shares"
    min_edge = max(
        num_setting("autonomy.min_net_edge"), num_setting("risk.min_edge_threshold")
    )
    if k.executable_edge < min_edge - 1e-9:
        return f"net edge {k.executable_edge * 100:.1f}pp < {min_edge * 100:.1f}pp"
    return None


def _decide_again(
    db: sqlite3.Connection, first: Candidate
) -> tuple[Candidate, Refusal | None]:
    """The book moved before the commit: one more look at the market, with a new
    size and a new limit, which may not run away from the first (§3.3)."""
    from ..trading.bankroll import get_bankroll

    market, why = fresh_market(first.market.id)
    if market is None:
        return first, Refusal(f"Cannot read the market again ({why})", "retryable")
    c = _decide(db, market, first.report, get_bankroll(db, True).available)
    if c.read_error:
        return c, Refusal(c.read_error, "retryable")
    if reason := _not_worth_it(c.kelly):
        return c, Refusal(reason)
    if c.kelly.side != first.kelly.side:
        return c, Refusal("the book moved to the other side", "retryable")
    slip = num_setting("autonomy.max_entry_slippage")
    if c.kelly.limit_price > first.kelly.limit_price + slip + 1e-9:
        return c, Refusal(
            f"the price moved from ${first.kelly.limit_price:.3f} to ${c.kelly.limit_price:.3f}, "
            f"more than autonomy.max_entry_slippage ({slip:g})",
            "retryable",
        )
    return c, None


def _enter(db: sqlite3.Connection, ctx: Cycle, c: Candidate) -> tuple[str, str | None]:
    """One runtime entry, sent with the last price Kelly sized as its limit: it
    never fills above it. Returns (status, reason)."""

    record = _decision_recorder(db, c)

    def buy(c: Candidate, *, whole: bool) -> tuple[str, Refusal | None]:
        req = OrderRequest(
            market=c.market,
            side=c.kelly.side,
            action="buy",
            shares=c.kelly.shares,
            limit_price=c.kelly.limit_price,
            paper=True,
            source="runtime",
            model_prob=c.report.probability_yes,
        )
        return _attempt(
            db,
            req,
            _entry_base(ctx, c),
            recheck=lambda d: quota_problem(d, ctx.run_id),
            whole=whole,
            record=record,
        )

    status, refusal = buy(c, whole=True)
    if refusal is not None and refusal.again:
        c, refusal = _decide_again(db, c)
        record = _decision_recorder(db, c)
        status = "rejected"
        if refusal is None:
            status, refusal = buy(c, whole=True)
    if refusal is None or status == "duplicate":
        return status, None
    sized = None if c.read_error else record
    _record_refusal(db, _entry_base(ctx, c), c.kelly.shares, refusal, sized)
    return status, refusal.reason


def _account_block(db: sqlite3.Connection, ctx: Cycle) -> str | None:
    """Why no entry is opened this cycle, whatever the market."""
    from ..trading.bankroll import get_bankroll

    if kill_switch_on():
        return "kill switch is on"
    if waits := start_problem(db):
        return f"the evidence epoch has not started: {waits}"
    if (reason := degraded_reason(db, ctx)) is not None:
        return f"degraded: {reason}"
    if realized_pnl_today(db, True) <= -num_setting("mandate.max_daily_loss"):
        return "daily loss limit reached"
    problem = get_bankroll(db, True).problem
    if problem:
        return problem
    cb = check_circuit_breaker(db, "paper", require_fresh=True)
    return f"circuit breaker: {cb.reason}" if cb.active else None


def step_entries(db: sqlite3.Connection) -> dict[str, int]:
    from ..trading.ai_policy import adaptive_kelly
    from ..trading.bankroll import get_bankroll

    ctx = current()
    if ctx.reconcile is None:
        raise StepSkipped("reconcile did not complete")
    if ctx.scan is None:
        raise StepSkipped("no scan results this cycle")
    counts: dict[str, Any] = {"entries": 0, "rejected": 0, "skipped": 0, "blocked": 0}
    block = _account_block(db, ctx)
    cands, tried, unread = _candidates(db, ctx, get_bankroll(db, True).available)
    if block is None and tried and unread * 2 > tried:
        block = f"degraded: {unread} of {tried} candidates' market data failed to fetch"
    for c in cands:
        # Ranked on the step's opening bankroll; sized on the bankroll now, as
        # the AI policy re-sizes it: an earlier entry this cycle spent cash.
        c.kelly = adaptive_kelly(
            c.market, c.report, get_bankroll(db, True).available, c.fetched
        )
        if db.execute(
            "SELECT 1 FROM autonomy_decisions WHERE kind = 'entry' AND market_id = ? AND report_id = ?"
            " AND blocked = 0 AND retryable IS NOT 1",
            (c.market.id, c.report.id),
        ).fetchone():
            continue  # a report produces at most one final entry decision (§5.1)
        base = _entry_base(ctx, c)
        cycle_block = block or quota_problem(db, ctx.run_id)
        if cycle_block:
            _record_refusal(db, base, c.kelly.shares, Refusal(cycle_block, "blocked"))
            counts["blocked"] += 1
            counts.setdefault("block_reason", cycle_block)
            continue
        if c.read_error:
            _record_refusal(db, base, None, Refusal(c.read_error, "retryable"))
            counts["rejected"] += 1
            continue
        if reason := _not_worth_it(c.kelly):
            record = _decision_recorder(db, c)
            with atomic(db):
                insert_decision(
                    db,
                    **base,
                    shares=c.kelly.shares,
                    status="skipped",
                    reason=reason[:300],
                    decision_event_id=record(db),
                    epoch_id=current_epoch_id(db),
                )
            counts["skipped"] += 1
            continue
        status, why = _enter(db, ctx, c)
        if status == "blocked":
            counts["blocked"] += 1
            counts.setdefault("block_reason", why)
        else:
            counts["entries" if status in ("filled", "partial") else "rejected"] += 1
    check_fills(db, ctx.run_id, "entry")
    result: dict[str, Any] = {k: v for k, v in counts.items() if k != "block_reason"}
    if block or "block_reason" in counts:
        result["warning"] = f"entries skipped: {block or counts['block_reason']}"
    return result
