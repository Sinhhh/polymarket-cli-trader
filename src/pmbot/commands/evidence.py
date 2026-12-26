"""`pmbot evidence`: progress of the evidence epoch, and `--read`, its one read
(roadmap v0.11.7 part B). Progress never shows a result. The read is made once, on
a copy of the database, and shown again after that."""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import time
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from ..autonomy import evidence as ev
from ..autonomy.epochs import evidence_plan
from ..cli.parse_args import ParsedArgs
from ..db import now_sec, start_of_utc_day
from ..db.repo import audit
from ..history.store import events
from ..utils.fmt import c
from ..utils.paths import app_path, ensure_app_home, sync_dir, write_atomic
from .run import runtime_lock
from .types import CommandResult

STARTED = "EVIDENCE_READ_STARTED"
READ = "EVIDENCE_READ"


@dataclass
class Progress:
    state: ev.State | None = None  # None: no evidence epoch
    days: int = 0
    days_without_run: int = 0
    budget_changes: list[dict[str, Any]] = field(default_factory=list)
    read_at: int | None = None
    verdict: str | None = None  # of a read already made
    epochs: list[dict[str, Any]] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)


def _plan(row: sqlite3.Row) -> ev.Plan:
    hash_ = evidence_plan(row["settings_json"]) or ""
    if hash_ not in ev.PLANS:
        raise RuntimeError(
            f"The plan of epoch {row['id']} ({hash_[:12]}…) is not in this pmbot: "
            "install the release that holds it."
        )
    return ev.PLANS[hash_]


def _record(db: sqlite3.Connection, type_: str, epoch_id: int) -> dict[str, Any] | None:
    for e in events(db, type_):
        if e["payload"].get("epoch_id") == epoch_id:
            return dict(e["payload"])
    return None


def _epochs(
    db: sqlite3.Connection, now: int, record: sqlite3.Connection
) -> list[dict[str, Any]]:
    """Every evidence epoch, void ones included (plan §8)."""
    out = []
    for e in ev.evidence_epochs(db):
        hash_ = evidence_plan(e["settings_json"]) or ""
        plan = ev.PLANS.get(hash_)
        s = ev.assess(db, e, plan, now) if plan else None
        done = _record(record, READ, e["id"])
        out.append(
            {
                "id": e["id"],
                "plan": hash_,
                "started_at": e["started_at"],
                "ended_at": e["ended_at"],
                "status": s.status if s else "unknown plan",
                "reason": s.reason if s else None,
                "verdict": done["verdict"] if done else None,
            }
        )
    return out


def _warnings(epochs: list[dict[str, Any]]) -> list[str]:
    n = Counter(e["plan"] for e in epochs)
    return [
        f"{k} evidence epochs were started under plan {h[:12]}…, which allows {ev.PLANS[h].max_epochs}"
        for h, k in n.items()
        if h in ev.PLANS and k > ev.PLANS[h].max_epochs
    ]


NOTHING = (
    "No evidence epoch: there is nothing to read. An epoch is a rehearsal until "
    "autonomy.evidence_plan holds the SHA-256 of the approved plan."
)


# --- the read ------------------------------------------------------------------------


def _open_copy(path: Path) -> sqlite3.Connection:
    d = sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro&immutable=1", uri=True)
    d.row_factory = sqlite3.Row
    return d


def _make_copy(db: sqlite3.Connection, path: Path) -> None:
    ensure_app_home()
    path.parent.mkdir(mode=0o700, exist_ok=True)
    path.unlink(missing_ok=True)  # of a read that crashed before it was recorded
    os.close(os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600))
    dest = sqlite3.connect(path)
    try:
        db.backup(dest)
        dest.execute("PRAGMA journal_mode = DELETE")  # one file, no WAL beside it
    finally:
        dest.close()
    with open(path, "rb") as f:
        os.fsync(f.fileno())
    sync_dir(path.parent)


def _sha256(path: Path) -> str:
    with open(path, "rb") as f:
        return hashlib.file_digest(f, "sha256").hexdigest()


def _start(
    db: sqlite3.Connection, row: sqlite3.Row, plan: ev.Plan, path: Path
) -> dict[str, Any]:
    """Copy the database, check the copy and record it. A copy that cannot be read
    is dropped, so that the read is still there after the repair."""
    now = now_sec()
    _make_copy(db, path)
    try:
        copy = _open_copy(path)
        try:
            why = ev.problem(copy, ev.assess(copy, row, plan, now), plan)
        finally:
            copy.close()
        if why:
            raise RuntimeError(
                f"The read was not made: {why}. Repair it from recorded data, or "
                "decide it under §8 of the plan."
            )
        payload = {
            "epoch_id": row["id"],
            "at": now,
            "copy": str(path),
            "sha256": _sha256(path),
        }
        audit(db, STARTED, None, payload)
    except BaseException:
        path.unlink(missing_ok=True)
        raise
    return payload


def _read(db: sqlite3.Connection, row: sqlite3.Row, plan: ev.Plan) -> dict[str, Any]:
    epoch_id = int(row["id"])
    folder = app_path("evidence")
    with runtime_lock():
        if done := _record(db, READ, epoch_id):  # another process, meanwhile
            return done
        path = folder / f"epoch-{epoch_id}.db"
        started = _record(db, STARTED, epoch_id) or _start(db, row, plan, path)
        if not path.exists() or _sha256(path) != started["sha256"]:
            raise RuntimeError(
                f"{path} is not the copy this read was started on: it is missing or "
                "was changed. Restore it; the read is never made on newer data."
            )
        copy = _open_copy(path)
        try:
            at = int(started["at"])
            state = ev.assess(copy, row, plan, at)
            result = {
                "epoch_id": epoch_id,
                "plan": state.plan,
                "started_at": state.started_at,
                "read_at": at,
                "copy_sha256": started["sha256"],
                **ev.compute(copy, state, plan),
                "epochs": _epochs(copy, at, db),
            }
        finally:
            copy.close()
        text = json.dumps(result, indent=2, ensure_ascii=False)
        write_atomic(folder / f"epoch-{epoch_id}.json", text + "\n")
        audit(db, READ, None, result)
        return dict(json.loads(text))


def _utc(t: int) -> str:
    return time.strftime("%Y-%m-%d %H:%M UTC", time.gmtime(t))


def _not_due(s: ev.State) -> str:
    assert s.earliest and s.latest
    return f"earliest {_utc(s.earliest)}, latest {_utc(s.latest)}"


def handle_evidence(a: ParsedArgs, db: sqlite3.Connection) -> CommandResult:
    rows = ev.evidence_epochs(db)
    if not rows:
        if a.read:
            raise RuntimeError(NOTHING)
        return CommandResult(Progress(), NOTHING)
    now = now_sec()
    row = rows[-1]
    if a.read:
        for r in rows[:-1]:  # one that is due and was never read comes first
            known = ev.PLANS.get(evidence_plan(r["settings_json"]) or "")
            if (
                known
                and not _record(db, READ, r["id"])
                and ev.assess(db, r, known, now).status == "due"
            ):
                row = r
                break
        if done := _record(db, READ, row["id"]):
            return CommandResult(done, "\n".join(render_result(done)))
    plan = _plan(row)
    state = ev.assess(db, row, plan, now)
    if a.read:
        # A read that was started goes on, whatever the ledger says by now.
        if not _record(db, STARTED, row["id"]):
            if state.status == "void":
                raise RuntimeError(
                    f"Epoch {row['id']} is void and is not read: {state.reason}."
                )
            if state.status == "not due":
                raise RuntimeError(f"The read is not due: {_not_due(state)}.")
        result = _read(db, row, plan)
        return CommandResult(result, "\n".join(render_result(result)))
    done = _record(db, READ, row["id"])
    until = min(x for x in (now, state.cutoff, state.ended_at) if x is not None)
    epochs = _epochs(db, now, db)
    p = Progress(
        state=state,
        days=(until - state.started_at) // ev.DAY,
        days_without_run=ev.days_without_run(
            db, state.started_at, start_of_utc_day(until)
        ),
        budget_changes=ev.budget_changes(db, state.epoch_id, until + 1),
        read_at=done["read_at"] if done else None,
        verdict=done["verdict"] if done else None,
        epochs=epochs,
        warnings=_warnings(epochs),
    )
    return CommandResult(p, "\n".join(render_progress(p)))


# --- text ----------------------------------------------------------------------------


def _epoch_lines(epochs: list[dict[str, Any]]) -> list[str]:
    out = []
    for e in epochs:
        end = _utc(e["ended_at"]) if e["ended_at"] else "now"
        text = f"  Epoch {e['id']}: {_utc(e['started_at'])} to {end}, plan {e['plan'][:12]}…: "
        text += e["verdict"] or e["status"]
        out.append(text + (f" ({e['reason']})" if e["reason"] else ""))
    return out


def render_progress(p: Progress) -> list[str]:
    s = p.state
    assert s is not None
    lines = [
        c.bold(f"Evidence epoch {s.epoch_id}") + f" · plan {s.plan[:12]}…",
        f"  Started        {_utc(s.started_at)} ({p.days} days)",
        f"  Events entered {s.events} of {s.events_needed}, {s.open_events} still open",
        f"  Days without a cycle {p.days_without_run} · research budget changed {len(p.budget_changes)} time(s)",
    ]
    if p.verdict and p.read_at:
        lines.append(
            f"  Read           read on {_utc(p.read_at)}: {p.verdict}. `pmbot evidence --read` shows it again."
        )
    elif s.status == "void":
        lines.append(c.yellow(f"  Read           void, never read: {s.reason}"))
    elif s.status == "due":
        why = f" ({s.reason}: {s.verdict})" if s.verdict else ""
        lines.append(f"  Read           due: `pmbot evidence --read`{why}")
    else:
        lines.append(f"  Read           not due: {_not_due(s)}")
    lines += [c.yellow(f"  ⚠ {w}") for w in p.warnings]
    if len(p.epochs) > 1:
        lines += ["", "Every evidence epoch:", *_epoch_lines(p.epochs)]
    return lines


def _money(x: float) -> str:
    return f"{'-' if x < 0 else '+'}${abs(x):,.2f}"


def _pct(x: float | None) -> str:
    return "not calculated" if x is None else f"{x * 100:+.2f}%"


def render_result(r: dict[str, Any]) -> list[str]:
    paint = c.green if r["verdict"] == "passed" else c.red
    lines = [
        c.bold(f"Evidence epoch {r['epoch_id']}: ") + paint(r["verdict"]),
        c.dim(f"  Counted up to {_utc(r['cutoff'])}, read on {_utc(r['read_at'])}"),
    ]
    if r["reason"]:
        lines.append(f"  Because {r['reason']}")
    lines.append("")
    for x in r["conditions"]:
        mark = {True: c.green("✓"), False: c.red("✗"), None: "–"}[x["ok"]]
        value = _pct(x["value"]) if x["n"] != 3 else f"{x['value'] * 100:.1f}%"
        lines.append(f"  {mark} {x['n']}. {x['name']}: {value} (needs {x['limit']})")
    if "main" in r:
        m, h = r["main"], r["holdout"]
        lines.append("")
        lines.append(
            f"  Main sample    {m['events']} events, {m['positions']} positions: {_money(m['net_pnl'])} on ${m['cost']:,.2f}"
        )
        if r["interval"]:
            lo, hi = r["interval"]
            lines.append(
                f"  Interval       {_pct(lo)} to {_pct(hi)} ({r['level']:.0%}, over events)"
            )
        lines.append(
            f"  Holdout        {h['events']} events, {h['positions']} positions: {_money(h['net_pnl'])} on ${h['cost']:,.2f}"
            if h
            else "  Holdout        stays closed: conditions 1 to 3 do not all hold"
        )
    lines += ["", c.bold("Decides nothing") + c.dim(" (results: main sample only)")]
    if "main" in r:
        lost, rest = r["counted_as_loss"], r["without_unresolved"]
        lines += [
            f"  Unresolved     {r['unresolved_events']} event(s) counted as lost; without them {_pct(rest['net_return'])}",
            f"  Counted as lost {lost['fee_unknown']} position(s) with an unknown fee, {lost['anomaly']} with an anomaly",
        ]
        if r["brier_model"] is not None:
            skill = "" if r["skill"] is None else f", skill {r['skill'] * 100:+.1f}%"
            lines.append(
                f"  Brier          {r['brier_model']:.3f}, market {r['brier_market']:.3f}{skill} ({r['scored_positions']} positions)"
            )
        for i, x in enumerate(r["categories"]):
            share = ""
            if i == 0 and x["share"] is not None:
                share = f", {x['share']:.0%} of the net P&L (the largest)"
            lines.append(
                f"  {x['category']:<14} {x['events']} events, {_money(x['net_pnl'])} on ${x['cost']:,.2f}{share}"
            )
    refused = ", ".join(f"{k} {n}" for k, n in sorted(r["not_filled"].items()))
    q = r["research"]
    lines += [
        f"  Not filled     {refused or 'none'}",
        f"  Days without a cycle {r['days_without_run']} · research budget changed {len(r['budget_changes'])} time(s)",
        f"  Research       {q['failed']} runs failed, {q['failed_provider_busy']} of them because the provider was busy;"
        f" {q['not_started']} not started",
        "",
        "Every evidence epoch:",
        *_epoch_lines(
            [
                {**e, "verdict": r["verdict"]} if e["id"] == r["epoch_id"] else e
                for e in r.get("epochs") or []
            ]
        ),
        "",
        "A pass turns nothing on: it allows a next step to be discussed.",
        'A fail means "not shown", which is not the same as "no edge".',
    ]
    return lines
