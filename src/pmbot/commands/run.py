"""`pmbot run --paper`: the paper runtime (roadmaps v0.10 and v0.11).

One cycle, in this order:
- reconcile: recover what an earlier crash left half-done (always);
- records the outcomes of resolved markets;
- records review observations (paper and shadow positions, cache only);
- exits: EXIT on a runtime paper position becomes a paper sell (autonomy only);
- runs the edge scan, within the existing research budgets and A/B sampling;
- entries: opens paper positions from this cycle's candidates (autonomy only).

With autonomy.paper off it places no order of any kind. Orders, when it is on,
are paper-only and built in pmbot.autonomy, never here: this module must not
import or call execute_order, place_*_order or sync_live (tests check it).

The scheduler is cron or a systemd timer (one cycle, then exit). `--interval`
loops in the process for machines without one. An OS lock (flock) keeps one
runtime at a time; the `runs` table is the heartbeat.
"""

from __future__ import annotations

import json
import os
import sqlite3
import threading
import time
from collections import Counter
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from typing import IO, Any, Literal

from ..cli.parse_args import ArgError, ParsedArgs
from ..db import now_sec, start_of_utc_day
from ..db.schema import SCHEMA_VERSION
from ..risk.mandate import kill_switch_on
from ..utils.bot_config import config_problem, num_setting
from ..utils.fmt import Column, c, format_table
from ..utils.paths import ensure_app_home
from .types import CommandResult

MIN_INTERVAL_MIN = 15
EXIT_OK, EXIT_PARTIAL, EXIT_BLOCKED, EXIT_LOCKED, EXIT_DB = 0, 1, 2, 3, 4
EXIT_SIGINT, EXIT_SIGTERM = 130, 143

RunStatus = Literal["running", "ok", "partial", "failed", "blocked", "interrupted"]


# --- lock ----------------------------------------------------------------------


class LockHeldError(Exception):
    pass


def lock_path() -> str:
    return str(ensure_app_home() / "run.lock")


@contextmanager
def runtime_lock() -> Iterator[None]:
    """One runtime at a time. The OS releases a flock when its process dies, so
    a crash never leaves a stale lock. The pid written in the file is for people
    reading it, never for deciding anything."""
    try:
        import fcntl
    except ImportError as e:  # pragma: no cover — POSIX only
        raise ArgError("pmbot run needs a POSIX system (flock)") from e
    f: IO[str] = open(lock_path(), "a+", encoding="utf-8")  # noqa: SIM115
    try:
        try:
            fcntl.flock(f.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as e:
            f.seek(0)
            holder = f.read().strip() or "another process"
            raise LockHeldError(f"pmbot run is already running ({holder})") from e
        f.seek(0)
        f.truncate()
        f.write(f"pid {os.getpid()} since {_utc(now_sec())}")
        f.flush()
        yield
    finally:
        f.close()  # releases the lock


def lock_is_held() -> bool:
    """Whether a runtime holds the lock now (a probe: taken and released at once)."""
    try:
        with runtime_lock():
            return False
    except LockHeldError:
        return True


# --- heartbeat -----------------------------------------------------------------


@dataclass
class StepResult:
    name: str
    status: Literal["ok", "failed", "skipped"]
    seconds: float = 0.0
    counts: dict[str, int] = field(default_factory=dict)
    error: str | None = None
    # A step that succeeded but saw failures inside it (research runs that
    # failed): shown, and does not make the cycle partial.
    warning: str | None = None
    # More counts, by group: kept for later, not in the one line per cycle.
    detail: dict[str, dict[str, int]] = field(default_factory=dict)


@dataclass
class RunRecord:
    id: int
    started_at: int
    finished_at: int | None
    status: str
    pid: int | None
    version: str | None
    steps: list[StepResult]
    note: str | None = None


def _start_row(db: sqlite3.Connection) -> int:
    from ..cli.main import _version

    __version__ = _version()
    cur = db.execute(
        "INSERT INTO runs (started_at, status, pid, version, steps_json) VALUES (?, 'running', ?, ?, '[]')",
        (now_sec(), os.getpid(), __version__),
    )
    db.commit()
    assert cur.lastrowid is not None
    return cur.lastrowid


def _finish_row(
    db: sqlite3.Connection,
    run_id: int,
    status: RunStatus,
    steps: list[StepResult],
    note: str | None = None,
) -> None:
    db.execute(
        "UPDATE runs SET finished_at = ?, status = ?, steps_json = ?, note = ? WHERE id = ?",
        (
            now_sec(),
            status,
            json.dumps([s.__dict__ for s in steps]),
            note,
            run_id,
        ),
    )
    db.commit()


def recent_runs(db: sqlite3.Connection, limit: int = 10) -> list[RunRecord]:
    rows = db.execute(
        "SELECT * FROM runs ORDER BY started_at DESC, id DESC LIMIT ?", (limit,)
    ).fetchall()
    out = []
    for r in rows:
        try:
            steps = [StepResult(**s) for s in json.loads(r["steps_json"] or "[]")]
        except (ValueError, TypeError):
            steps = []
        out.append(
            RunRecord(
                id=r["id"],
                started_at=r["started_at"],
                finished_at=r["finished_at"],
                status=r["status"],
                pid=r["pid"],
                version=r["version"],
                steps=steps,
                note=r["note"],
            )
        )
    return out


# --- one cycle -------------------------------------------------------------------


def _preflight(db: sqlite3.Connection) -> str | None:
    problem = config_problem()
    if problem:
        return f"config: {problem}"
    row = db.execute("SELECT value FROM meta WHERE key = 'schema_version'").fetchone()
    if not row or int(row[0]) != SCHEMA_VERSION:
        return f"database schema is {row[0] if row else 'unknown'}, expected {SCHEMA_VERSION}"
    return None


def _since(db: sqlite3.Connection, sql: str, t0: int) -> int:
    return int(db.execute(sql, (t0,)).fetchone()[0])


def step_settlements(db: sqlite3.Connection) -> dict[str, int]:
    from ..eval.settle import sync_settlements

    s = sync_settlements(db, patient=True)
    out: dict[str, Any] = {
        "checked": s.checked,
        "resolutions_recorded": s.resolutions_recorded,
        "positions_settled": s.positions_settled,
    }
    if s.conflicts:
        out["warning"] = f"{s.conflicts} market(s) pay something else than was booked"
    if s.network_retries:
        out["network_retries"] = s.network_retries
    return out


def step_review(db: sqlite3.Connection) -> dict[str, int]:
    from ..autonomy.steps import record_unreviewed
    from ..history.review import record_review
    from .review import FetchedBook, build_review

    counts: dict[str, int] = {}
    for name, shadow in (("paper_positions", False), ("shadow_positions", True)):
        books: dict[str, FetchedBook] = {}
        data = build_review(
            db, paper=True, refresh=False, books_out=books, shadow=shadow
        )
        if data.rows:
            record_review(db, data, books, paper=True)
        counts[name] = len(data.rows)
        if not shadow:
            _cycle().review_rows = list(data.rows)  # the exits step reads them
            record_unreviewed(db, _cycle())
    return counts


def _cycle() -> Any:
    from ..autonomy.steps import current

    return current()


def step_reconcile(db: sqlite3.Connection) -> dict[str, int]:
    from ..autonomy.steps import step_reconcile as reconcile_step

    return reconcile_step(db)


def step_held_refresh(db: sqlite3.Connection) -> dict[str, int]:
    from ..autonomy.steps import step_held_refresh as refresh_step

    return refresh_step(db)


def step_exits(db: sqlite3.Connection) -> dict[str, int]:
    from ..autonomy.steps import step_exits as exits_step

    return exits_step(db)


def step_entries(db: sqlite3.Connection) -> dict[str, int]:
    from ..autonomy.steps import step_entries as entries_step

    return entries_step(db)


def step_scan(db: sqlite3.Connection) -> dict[str, int]:
    from .scan import run_scan

    t0, ctx = now_sec(), _cycle()
    days = num_setting("runtime.closing_within_days")
    r = run_scan(
        db,
        limit=int(num_setting("runtime.scan_limit")),
        min_edge=num_setting("alerts.min_edge"),
        min_liquidity=num_setting("scan.min_liquidity"),
        closing_within_days=days if days > 0 else None,
        cache_only=False,
        patience=ctx.patience,
    )
    ctx.scan, ctx.researched, ctx.research_blocked = (
        r,
        r.researched,
        r.research_blocked,
    )
    failed = [
        str(json.loads(p).get("error"))
        for (p,) in db.execute(
            "SELECT payload FROM audit_log WHERE type = 'RESEARCH_FAILED' AND timestamp >= ? ORDER BY id",
            (t0,),
        )
    ]
    ctx.research_failed = len(failed)
    warning = (
        f"research blocked: {r.research_blocked}"
        if r.research_blocked
        else "; ".join(
            ([f"{len(failed)} research run(s) failed"] if failed else [])
            + (
                [f"provider busy, {r.not_started} market(s) not started"]
                if r.not_started
                else []
            )
            + ([f"first: {failed[0]}"] if failed else [])
            + (
                [f"{r.untagged} market(s) without usable tags left out"]
                if r.untagged
                else []
            )
        )
    )
    return {
        "scanned": r.scanned,
        "researched": r.researched,
        "alerts": _since(db, "SELECT COUNT(*) FROM alerts WHERE timestamp >= ?", t0),
        "ab_shadows": _since(
            db,
            "SELECT COUNT(*) FROM research_reports WHERE shadow = 1 AND created_at >= ?",
            t0,
        ),
        "budget_exhausted": int(r.budget_exhausted),
        "research_failed": len(failed),
        "research_blocked": int(r.research_blocked is not None),
        "not_started": r.not_started,
        "untagged": r.untagged,
        "detail": {"funnel": r.funnel, "categories": r.categories},  # type: ignore[dict-item]
        **({"warning": warning} if warning else {}),  # type: ignore[dict-item]
    }


Step = tuple[str, Callable[[sqlite3.Connection], dict[str, int]]]

# Recover first, then settle; what is held is researched before it is reviewed,
# and exits come before entries (roadmap v0.11 §3, v0.11.1 §5.1). Held refresh,
# exits and entries run only with autonomy.paper on: otherwise the cycle is v0.10's
# plus reconcile.
STEPS: list[Step] = [
    ("reconcile", step_reconcile),
    ("settlements", step_settlements),
    ("held_refresh", step_held_refresh),
    ("review", step_review),
    ("exits", step_exits),
    ("scan", step_scan),
    ("entries", step_entries),
]
AUTONOMY_STEPS = frozenset({"held_refresh", "exits", "entries"})


@dataclass
class CycleResult:
    run_id: int
    status: RunStatus
    steps: list[StepResult]
    note: str | None = None
    # What the backup, the alerts or the heartbeat after it could not do.
    notices: list[str] = field(default_factory=list)

    @property
    def exit_code(self) -> int:
        return {
            "ok": EXIT_OK,
            "partial": EXIT_PARTIAL,
            "blocked": EXIT_BLOCKED,
            "interrupted": EXIT_SIGINT,
        }.get(self.status, EXIT_PARTIAL)


def run_cycle(
    db: sqlite3.Connection,
    stop: threading.Event | None = None,
    steps: list[Step] | None = None,
) -> CycleResult:
    """One cycle under a held lock. A step that fails is recorded and the next
    one still runs; nothing is retried here (the next cycle does). A preflight
    problem blocks the whole cycle. `stop` is checked between steps."""
    from ..autonomy.steps import StepSkipped, autonomy_on, begin_cycle

    run_id = _start_row(db)
    ctx = begin_cycle(run_id)
    results: list[StepResult] = []
    problem = _preflight(db)
    if problem:
        _finish_row(db, run_id, "blocked", results, problem)
        return CycleResult(run_id, "blocked", results, problem)
    on = autonomy_on()
    for name, fn in steps if steps is not None else STEPS:
        if name in AUTONOMY_STEPS and not on:
            continue
        if stop is not None and stop.is_set():
            results.append(StepResult(name, "skipped"))
            continue
        t = time.monotonic()
        try:
            counts = dict(fn(db))
            warning = counts.pop("warning", None)
            detail: Any = counts.pop("detail", None)
            results.append(
                StepResult(
                    name,
                    "ok",
                    round(time.monotonic() - t, 2),
                    counts,
                    warning=str(warning) if warning else None,
                    detail=detail or {},
                )
            )
        except KeyboardInterrupt:
            results.append(
                StepResult(
                    name, "failed", round(time.monotonic() - t, 2), error="interrupted"
                )
            )
            _finish_row(db, run_id, "interrupted", results)
            raise
        except StepSkipped as why:
            results.append(StepResult(name, "skipped", error=str(why)))
        except sqlite3.DatabaseError:
            raise  # the heartbeat itself cannot be trusted: exit 4
        except Exception as err:  # noqa: BLE001 — one step must not sink the cycle
            db.rollback()
            ctx.failed_steps.append(name)
            results.append(
                StepResult(
                    name,
                    "failed",
                    round(time.monotonic() - t, 2),
                    error=f"{type(err).__name__}: {err}"[:300],
                )
            )
    if stop is not None and stop.is_set():
        status: RunStatus = "interrupted"
    elif any(s.status == "failed" for s in results):
        status = "partial"
    else:
        status = "ok"
    _finish_row(db, run_id, status, results)
    return CycleResult(run_id, status, results)


# --- status ----------------------------------------------------------------------


def _in_window(hour: int, window: tuple[int, int]) -> bool:
    start, end = window
    return start <= hour <= end if start <= end else hour >= start or hour <= end


def active_seconds(t0: float, t1: float, window: tuple[int, int] | None) -> float:
    """Seconds between t0 and t1 that fall inside the active local hours
    (`runtime.active_hours`; None = every hour). Stepped per hour on whole-hour
    boundaries, so a local offset of a fraction of an hour is read to the hour.
    Past 60 days the rest counts in full: that gap is a miss whatever the window."""
    if window is None or t1 <= t0:
        return max(0.0, t1 - t0)
    total, t, steps = 0.0, float(t0), 0
    while t < t1:
        if steps >= 60 * 24:
            return total + (t1 - t)
        nxt = min(float((int(t) // 3600 + 1) * 3600), t1)
        if _in_window(time.localtime(t).tm_hour, window):
            total += nxt - t
        t, steps = nxt, steps + 1
    return total


def active_window() -> tuple[int, int] | None:
    """runtime.active_hours parsed; a bad stored value counts as every hour
    (config_problem reports it and blocks the cycle)."""
    from ..utils.bot_config import parse_active_hours, str_setting

    try:
        return parse_active_hours(str_setting("runtime.active_hours"))
    except ValueError:
        return None


@dataclass
class DataProgress:
    """How far the collected data is from a read, as counts only: no score is
    shown here (no peeking, roadmap v0.9 §9.7)."""

    research_mode: str
    resolved_events: int  # what a conclusion needs min_sample of
    resolved_markets: int  # first forecast per market, resolved and point in time
    unresolved_markets: int
    min_sample: int
    ab_pairs: int  # under the current prompt and policy hashes
    ab_scored: int
    ab_older: int  # under older ones: history only, never scored
    next_read_at: int | None  # None: a read may be recorded now


def data_progress(db: sqlite3.Connection) -> DataProgress:
    from ..eval.ab import (
        build_pairs,
        classify_pair,
        current_hashes,
        made_under,
        next_read_at,
    )
    from ..eval.clusters import cluster_key
    from ..eval.forecast import MIN_SAMPLE, cohorts, load_forecasts
    from ..research.roles import research_mode

    mode = research_mode()
    recs = load_forecasts(db, mode=mode)
    resolved = [r for r in recs if r.status == "resolved"]
    first = cohorts(resolved)["first"]
    first_resolved = {r.market_id for r in first}
    unresolved = {r.market_id for r in recs if r.status == "unresolved"}
    pairs = build_pairs(load_forecasts(db, include_shadows=True))
    current = current_hashes()
    same = [p for p in pairs if made_under(p, current)]
    return DataProgress(
        research_mode=mode,
        resolved_events=len({cluster_key(r.market_id, r.event_id) for r in first}),
        resolved_markets=len(first_resolved),
        unresolved_markets=len(unresolved - first_resolved),
        min_sample=MIN_SAMPLE,
        ab_pairs=len(same),
        ab_scored=sum(1 for p in same if classify_pair(p, current) == "scored"),
        ab_older=len(pairs) - len(same),
        next_read_at=next_read_at(db),
    )


@dataclass
class RuntimeStatus:
    lock_held: bool
    last: RunRecord | None
    last_ok_at: int | None
    missed: bool
    crashed: list[int]
    week: dict[str, int]
    research: dict[str, Any]
    runs: list[RunRecord]
    kill_switch: bool
    expected_interval_min: float
    active_hours: tuple[int, int] | None = None
    in_active_hours: bool = True
    progress: DataProgress | None = None
    # Research runs that failed today (UTC): time, market, mode, reason.
    failures_today: list[dict[str, Any]] = field(default_factory=list)
    # Research stopped by an account error and not run successfully since:
    # {"since": unix seconds, "reason": str}, else None.
    research_blocked: dict[str, Any] | None = None
    # autonomy.status.AutonomyStatus, or None when autonomy never ran (v0.11 §10).
    autonomy: Any = None
    scan_week: dict[str, Any] | None = None


def research_blocked(db: sqlite3.Connection) -> dict[str, Any] | None:
    """The latest RESEARCH_BLOCKED today, unless a research run has succeeded
    since: since when, and why."""
    row = db.execute(
        "SELECT timestamp, payload FROM audit_log WHERE type = 'RESEARCH_BLOCKED' AND timestamp >= ? ORDER BY id DESC LIMIT 1",
        (start_of_utc_day(),),
    ).fetchone()
    if row is None:
        return None
    ok_since = db.execute(
        "SELECT 1 FROM research_usage WHERE report_id IS NOT NULL AND created_at >= ? LIMIT 1",
        (row[0],),
    ).fetchone()
    if ok_since:
        return None
    return {"since": int(row[0]), "reason": str(json.loads(row[1]).get("reason"))}


BUSY_LIMIT = 0.1  # share of research runs ended by a busy provider


def research_runs(db: sqlite3.Connection) -> dict[str, int]:
    """Today's research runs by how they ended, and the last 7 days' share that
    a busy provider ended (roadmap v0.11.7 §A6)."""
    from ..research import HELD_REFRESH

    today = start_of_utc_day()
    busy = "error LIKE 'ProviderBusy:%'"

    def n(sql: str, *args: Any) -> int:
        return int(db.execute(sql, args).fetchone()[0] or 0)

    reports = (
        "SELECT COUNT(*) FROM research_reports WHERE shadow = 0 AND created_at >= ?"
    )
    usage = (
        "SELECT COUNT(*) FROM research_usage WHERE created_at >= ?"
        " AND charged != 'rejected'"
    )
    return {
        "reports_today": n(reports, today),
        "held_today": n(reports + " AND purpose = ?", today, HELD_REFRESH),
        "failed_today": n(
            "SELECT COUNT(*) FROM research_usage WHERE created_at >= ? AND error IS NOT NULL",
            today,
        ),
        "busy_today": n(f"{usage} AND {busy}", today),
        "not_started_today": n(
            "SELECT SUM(json_extract(payload, '$.not_started')) FROM audit_log"
            " WHERE type = 'PROVIDER_BUSY' AND timestamp >= ?",
            today,
        ),
        "runs_7d": n(usage, now_sec() - 7 * 86_400),
        "busy_7d": n(f"{usage} AND {busy}", now_sec() - 7 * 86_400),
    }


def scan_week(db: sqlite3.Connection) -> dict[str, Any] | None:
    """Where the markets of the last 7 days' scans went, summed. A market is in it
    once for every scan that fetched it."""
    total: dict[str, Any] = {"scans": 0, "funnel": Counter(), "categories": Counter()}
    for (steps,) in db.execute(
        "SELECT steps_json FROM runs WHERE started_at >= ?", (now_sec() - 7 * 86_400,)
    ):
        for s in json.loads(steps or "[]"):
            detail = s.get("detail") or {}
            if "funnel" in detail:
                total["scans"] += 1
                total["funnel"].update(detail["funnel"])
                total["categories"].update(detail["categories"])
    if not total["scans"]:
        return None
    return {k: dict(v) if isinstance(v, Counter) else v for k, v in total.items()}


def _scan_lines(w: dict[str, Any]) -> list[str]:
    n, f = w["scans"], w["funnel"]

    def avg(x: int) -> str:
        return f"{x / n:.1f}".removesuffix(".0")

    out = " · ".join(
        f"{avg(f[k])} {label}"
        for k, label in (
            ("not_tradable", "not tradable"),
            ("price", "price near 0 or 1"),
            ("timing", "result may be public"),
            ("crypto_price", "crypto price"),
            ("untagged", "no usable tags"),
            ("over_limit", "over scan_limit"),
        )
        if f.get(k)
    )
    lines = [
        f"  Scan, 7 days   {n} scan(s), on average {avg(f['fetched'])} fetched → "
        f"{avg(f['eligible'])} eligible in {avg(f['events'])} events "
        f"({avg(f['fresh_report'])} with a fresh report, "
        f"{avg(f['over_budget'])} over the budget)"
    ]
    if out:
        lines.append(f"    left out     {out}")
    if all_ := sum(w["categories"].values()):
        shares = sorted(w["categories"].items(), key=lambda x: (-x[1], x[0]))
        lines.append(
            "    categories   " + " · ".join(f"{k} {v / all_:.0%}" for k, v in shares)
        )
    return lines


def _token_lines(r: dict[str, Any]) -> list[str]:
    t, w = r["tokens_today"], r["tokens_7d"]
    if not w["measured"]:
        return []
    n = w["measured"]
    return [
        f"  Tokens today   {t['input']:,} in · {t['output']:,} out"
        + (f" ({t['unknown']} run(s) without a full count)" if t["unknown"] else ""),
        f"    7 days       {w['measured_input'] // n:,} in / "
        f"{w['measured_output'] // n:,} out a run, over {n} measured",
    ]


def _runs_lines(r: dict[str, Any]) -> list[str]:
    parts = [f"{r['reports_today']} reports"]
    if r["held_today"]:
        parts[0] += f" ({r['held_today']} for held positions)"
    if r["failed_today"]:
        parts.append(
            f"{r['failed_today']} failed ({r['busy_today']} provider busy)"
            if r["busy_today"]
            else f"{r['failed_today']} failed"
        )
    if r["not_started_today"]:
        parts.append(f"{r['not_started_today']} not started")
    lines = ["  Runs today     " + " · ".join(parts)]
    if r["busy_7d"] > BUSY_LIMIT * r["runs_7d"]:
        lines.append(
            c.yellow(
                f"  ⚠ {r['busy_7d']} of {r['runs_7d']} research runs in 7 days ended with a "
                "busy provider: this model is not fit for an evidence epoch."
            )
        )
    return lines


def _autonomy_status(db: sqlite3.Connection, last: RunRecord | None) -> Any:
    from ..autonomy.status import autonomy_status

    degraded = None
    if last is not None:
        if last.status in ("partial", "blocked"):
            degraded = f"last cycle #{last.id} was {last.status}"
        for st in last.steps:
            if st.name == "entries" and st.warning and "degraded" in st.warning:
                degraded = st.warning.split("degraded: ", 1)[-1]
    return autonomy_status(db, degraded)


def runtime_status(db: sqlite3.Connection) -> RuntimeStatus:
    from ..research import research_runs_today
    from ..research.roles import tokens_used, usage_today

    held = lock_is_held()
    runs = recent_runs(db)
    ok = db.execute("SELECT MAX(finished_at) FROM runs WHERE status = 'ok'").fetchone()[
        0
    ]
    expected = num_setting("runtime.expected_interval_min")
    window = active_window()
    now = now_sec()
    in_hours = window is None or _in_window(time.localtime(now).tm_hour, window)
    any_run = bool(runs)
    # Only time inside the active hours counts toward a miss: the night before
    # an 08:07 run is not one. Since the last ok, or else since the first run.
    since = ok if ok is not None else (min(r.started_at for r in runs) if runs else now)
    missed = any_run and active_seconds(since, now, window) > 2 * expected * 60
    # A running row with nobody holding the lock: its process died mid-cycle.
    crashed = [r.id for r in runs if r.status == "running"] if not held else []
    week = {
        str(r[0]): int(r[1])
        for r in db.execute(
            "SELECT status, COUNT(*) FROM runs WHERE started_at >= ? GROUP BY status",
            (now_sec() - 7 * 86_400,),
        )
    }
    used = usage_today(db)
    return RuntimeStatus(
        lock_held=held,
        last=runs[0] if runs else None,
        last_ok_at=ok,
        missed=missed,
        crashed=crashed,
        week=week,
        research={
            "markets_today": research_runs_today(db),
            "daily_limit": int(num_setting("research.daily_limit")),
            "llm_calls_today": used.llm_calls,
            "max_llm_calls_per_day": int(num_setting("research.max_llm_calls_per_day")),
            "web_searches_today": used.web_searches,
            "max_web_searches_per_day": int(
                num_setting("research.max_web_searches_per_day")
            ),
            **research_runs(db),
            "tokens_today": tokens_used(db, start_of_utc_day()),
            "tokens_7d": tokens_used(db, now_sec() - 7 * 86_400),
        },
        failures_today=[
            dict(r)
            for r in db.execute(
                """SELECT created_at, market_id, research_mode, llm_calls, web_searches, error
                   FROM research_usage WHERE error IS NOT NULL AND created_at >= ?
                   ORDER BY created_at DESC, id DESC""",
                (start_of_utc_day(),),
            )
        ],
        research_blocked=research_blocked(db),
        autonomy=_autonomy_status(db, runs[0] if runs else None),
        runs=runs,
        kill_switch=kill_switch_on(),
        expected_interval_min=expected,
        active_hours=window,
        in_active_hours=in_hours,
        progress=data_progress(db) if any_run else None,
        scan_week=scan_week(db),
    )


def status_line(db: sqlite3.Connection) -> str | None:
    """One line for `pmbot status`, or None when the runtime never ran."""
    if not db.execute("SELECT 1 FROM runs LIMIT 1").fetchone():
        return None
    s = runtime_status(db)
    last_ok = "never" if s.last_ok_at is None else _ago(s.last_ok_at)
    flag = (
        c.red(" · CRASHED run")
        if s.crashed
        else c.yellow(" · MISSED") if s.missed else ""
    )
    return f"Paper runtime: last ok {last_ok}{flag}  (pmbot run --status)"


def _utc(ts: int) -> str:
    return time.strftime("%Y-%m-%d %H:%M UTC", time.gmtime(ts))


def _ago(ts: int) -> str:
    d = max(0, now_sec() - ts)
    if d < 3600:
        return f"{d // 60} min ago"
    if d < 86_400:
        return f"{d / 3600:.1f} h ago"
    return f"{d / 86_400:.1f} days ago"


def _steps_text(steps: list[StepResult]) -> str:
    parts = []
    for s in steps:
        mark = {"ok": "✓", "failed": "✗", "skipped": "–"}[s.status]
        detail = ", ".join(f"{k} {v}" for k, v in s.counts.items() if v)
        parts.append(f"{mark} {s.name}" + (f" ({detail})" if detail else ""))
    return " · ".join(parts)


def render_cycle(r: CycleResult) -> str:
    color = {"ok": c.green, "partial": c.yellow}.get(r.status, c.red)
    lines = [color(f"Paper runtime cycle #{r.run_id}: {r.status}")]
    if r.note:
        lines.append(c.yellow(f"  ⚠ {r.note}"))
    if r.steps:
        lines.append("  " + _steps_text(r.steps))
    for s in r.steps:
        if s.error:
            lines.append(c.red(f"  ✗ {s.name}: {s.error}"))
        if s.warning:
            lines.append(c.yellow(f"  ⚠ {s.name}: {s.warning}"))
    lines += [c.yellow(f"  ⚠ {n}") for n in r.notices]
    return "\n".join(lines)


def render_status(s: RuntimeStatus) -> str:
    lines = [c.bold("Paper runtime")]
    if s.last is None:
        lines.append(
            c.dim(
                "  Never run. Schedule `pmbot run --paper` with cron or a systemd timer."
            )
        )
    else:
        now_text = "running (lock held)" if s.lock_held else "idle"
        if s.active_hours is not None:
            a, b = s.active_hours
            now_text += (
                f"  (active hours {a:02d}:00-{b:02d}:59 local"
                + ("" if s.in_active_hours else "; outside them, no run expected")
                + ")"
            )
        lines.append(f"  Now            {now_text}")
        lines.append(
            f"  Last run       #{s.last.id} {s.last.status}, started {_ago(s.last.started_at)}"
        )
        lines.append(
            "  Last ok        "
            + ("never" if s.last_ok_at is None else _ago(s.last_ok_at))
            + f"  (expected every {s.expected_interval_min:g} min)"
        )
        lines.append(
            "  Last 7 days    "
            + (", ".join(f"{n} {k}" for k, n in sorted(s.week.items())) or "none")
        )
    if s.crashed:
        lines.append(
            c.red(
                f"  ✗ Run(s) {', '.join(f'#{i}' for i in s.crashed)} stopped mid-cycle (crashed)."
            )
        )
    if s.missed:
        lines.append(
            c.yellow(
                "  ⚠ Missed: no ok run within twice the expected interval"
                + (" (active hours only)." if s.active_hours is not None else ".")
            )
        )
    if s.last is not None:
        for st in s.last.steps:
            if st.warning:
                lines.append(c.yellow(f"  ⚠ Last run, {st.name}: {st.warning}"))
    if s.autonomy is not None:
        from ..autonomy.status import render_autonomy

        lines += render_autonomy(s.autonomy)
    if s.research_blocked:
        rb = s.research_blocked
        lines.append(
            c.red(
                f"  ⛔ Research blocked: {rb['reason']} "
                f"(since {_utc(rb['since'])[11:16]} UTC). Scans use cached reports until it is fixed."
            )
        )
    if s.failures_today:
        f = s.failures_today
        lines.append(
            c.yellow(
                f"  ⚠ {len(f)} research run(s) failed today, charged "
                f"{sum(x['llm_calls'] for x in f)} LLM calls and "
                f"{sum(x['web_searches'] for x in f)} web searches "
                "(worst case each; nothing for one the API refused). Latest:"
            )
        )
        for x in f[:3]:
            lines.append(
                c.dim(
                    f"    {_utc(x['created_at'])[11:16]} {x['research_mode']} "
                    f"{x['market_id']}: {x['error']}"
                )
            )
    if s.kill_switch:
        lines.append(
            c.dim("  Kill switch is on (the runtime opens no exposure; it still runs).")
        )
    r = s.research
    lines.append(
        f"  Research today {r['markets_today']}/{r['daily_limit']} markets · "
        f"{r['llm_calls_today']}/{r['max_llm_calls_per_day']} LLM calls · "
        f"{r['web_searches_today']}/{r['max_web_searches_per_day']} web searches"
    )
    lines += _runs_lines(r) + _token_lines(r)
    if s.scan_week is not None:
        lines += _scan_lines(s.scan_week)
    if s.progress is not None:
        lines += _progress_lines(s.progress)
    if s.runs:
        lines += [
            "",
            format_table(
                [
                    Column("#", "right"),
                    Column("Started"),
                    Column("Status"),
                    Column("Steps"),
                ],
                [
                    [str(x.id), _utc(x.started_at), x.status, _steps_text(x.steps)]
                    for x in s.runs
                ],
            ),
        ]
    return "\n".join(lines)


def _progress_lines(p: DataProgress) -> list[str]:
    need = max(0, p.min_sample - p.resolved_events)
    lines = [
        f"  Data ({p.research_mode})  {p.resolved_events}/{p.min_sample} resolved events"
        f" ({p.resolved_markets} markets)"
        + (
            f" (need {need} more before any conclusion)"
            if need
            else " (minimum reached)"
        )
        + f" · {p.unresolved_markets} awaiting resolution"
    ]
    if p.ab_pairs:
        if p.next_read_at is not None:
            due = f"next recorded read {_utc(p.next_read_at)[:10]}"
        elif p.ab_scored:
            due = "a read may be recorded now (`pmbot backtest --mode ab --record`)"
        else:
            due = "first read once a pair is scored"
        lines.append(
            f"  A/B            {p.ab_pairs} pairs, {p.ab_scored} scored · {due}"
        )
    if p.ab_older:
        lines.append(
            c.dim(
                f"                 {p.ab_older} older pair(s) under other prompts, history only"
            )
        )
    return lines


# --- command ---------------------------------------------------------------------


def _cycle_and_report(db: sqlite3.Connection, stop: threading.Event) -> CycleResult:
    """A cycle, then what an unattended machine needs (ops/): it cannot change the
    cycle's result."""
    from ..ops.notify import after_cycle

    r = run_cycle(db, stop)
    r.notices = after_cycle(db, r)
    return r


def handle_run(
    a: ParsedArgs,
    db: sqlite3.Connection,
    stop: threading.Event,
    on_cycle: Callable[[str], None] | None = None,
    stop_code: Callable[[], int] = lambda: EXIT_SIGINT,
) -> CommandResult:
    """`stop_code` gives the exit code for the signal that set `stop` (130 for
    SIGINT, 143 for SIGTERM)."""
    if a.status:
        s = runtime_status(db)
        return CommandResult(s, render_status(s))
    if a.paper is not True:
        raise ArgError(
            "pmbot run needs --paper: only the paper runtime exists (it places no orders)"
        )
    if a.interval is not None and a.interval < MIN_INTERVAL_MIN:
        raise ArgError(f"--interval is in minutes, at least {MIN_INTERVAL_MIN}")
    try:
        with runtime_lock():
            if a.interval is None:
                r = _cycle_and_report(db, stop)
                code = stop_code() if r.status == "interrupted" else r.exit_code
                return CommandResult(r, render_cycle(r), exit_code=code)
            # The lock is held for the life of the loop: a cron tick meanwhile is refused.
            last: CycleResult | None = None
            while not stop.is_set():
                last = _cycle_and_report(db, stop)
                if on_cycle:
                    on_cycle(render_cycle(last))
                stop.wait(a.interval * 60)
            assert last is not None
            return CommandResult(last, c.dim("Stopped."), exit_code=stop_code())
    except sqlite3.DatabaseError as e:
        msg = f"Database error, the heartbeat cannot be trusted: {e}"
        return CommandResult({"error": msg}, c.red(msg), exit_code=EXIT_DB)
    except LockHeldError as e:
        return CommandResult(
            {"locked": True, "message": str(e)}, c.yellow(str(e)), exit_code=EXIT_LOCKED
        )
