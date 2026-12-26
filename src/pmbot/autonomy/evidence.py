"""The one read of the P3 evidence plan (roadmap v0.11.7 part B): when it is due,
and what it says. Nothing here writes, reads a price or calls a model.

Everything is counted as it stood at the cut-off, from fills and settlements, so
the result does not depend on when the command is run. The rules the plan leaves
open are fixed in §B4 of the roadmap; each is marked here with its number."""

from __future__ import annotations

import hashlib
import json
import sqlite3
from collections import Counter
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from typing import Any

from ..db import start_of_utc_day
from ..db.schema import resolution_payout
from ..eval.brier import Forecast, brier_score, skill_score
from ..eval.clusters import bootstrap_interval, cluster_key
from ..eval.settle import conflicted_markets
from ..history.store import RESOLUTION, events
from .epochs import evidence_plan, start_account
from .reconcile import PNL_EPS, find_anomalies

DAY = 86_400
_DUST = 1e-5  # shares; the ledger closes a position with less than 1e-6 left


@dataclass(frozen=True)
class Plan:
    """The numbers of an approved plan (§B2)."""

    strategy: str  # the version it was approved for: no epoch starts under another
    events: int
    min_days: int
    max_days: int
    settle_days: int  # after the last event of the sample was entered
    level: float
    draws: int
    seed: int
    min_return: float
    max_drawdown: float
    holdout: int  # one event in this many
    max_epochs: int  # evidence epochs started under one plan


P3 = Plan(
    strategy="v4.0",
    events=600,
    min_days=90,
    max_days=365,
    settle_days=45,
    level=0.96,
    draws=10_000,
    seed=0,
    min_return=0.03,
    max_drawdown=0.2,
    holdout=5,
    max_epochs=2,
)
# By the SHA-256 of the plan file. A plan approved again needs its own line.
PLANS = {"ca7b1f008e68096fdce499fe3fd42feae6c3811401fc2549c0bda9145dd47405": P3}


def in_holdout(event_id: str, plan: Plan) -> bool:
    return int(hashlib.sha256(event_id.encode()).hexdigest(), 16) % plan.holdout == 0


# --- the ledger at a moment ----------------------------------------------------------


@dataclass
class _Position:
    row: sqlite3.Row
    event: str  # cluster key
    fills: list[sqlite3.Row] = field(default_factory=list)
    settled_at: int | None = None
    payout_yes: float | None = None

    @property
    def id(self) -> int:
        return int(self.row["id"])

    def first_buy(self) -> tuple[int, int] | None:
        return min(
            ((f["timestamp"], f["id"]) for f in self.fills if f["action"] == "buy"),
            default=None,
        )

    def at(self, cut: int) -> _Books:
        """What the fills and the settlement before `cut` add up to."""
        b = _Books()
        for f in self.fills:
            if f["timestamp"] >= cut:
                continue
            amount = f["shares"] * f["price"]
            if f["action"] == "buy":
                b.paid += amount
                b.buy_fees += f["fee"] or 0
                b.shares += f["shares"]
            else:
                b.received += amount
                b.sell_fees += f["fee"] or 0
                b.shares -= f["shares"]
            b.fee_unknown |= f["fee"] is None
        if self.settled_at is not None and self.settled_at < cut:
            assert self.payout_yes is not None
            yes = self.row["side"] == "yes"
            b.received += b.shares * (self.payout_yes if yes else 1 - self.payout_yes)
        else:
            b.open = b.shares > _DUST
        return b


@dataclass
class _Books:
    paid: float = 0.0
    received: float = 0.0
    buy_fees: float = 0.0
    sell_fees: float = 0.0
    shares: float = 0.0  # as the fills say, before any settlement
    fee_unknown: bool = False
    open: bool = False

    @property
    def cost(self) -> float:  # rule 1
        return self.paid + self.buy_fees

    @property
    def net(self) -> float:  # rule 5: what is still open counts 0
        return self.received - self.paid - self.buy_fees - self.sell_fees


def _positions(db: sqlite3.Connection, epoch_id: int) -> list[_Position]:
    rows = db.execute(
        "SELECT * FROM positions WHERE paper = 1 AND source = 'runtime' AND epoch_id = ? ORDER BY id",
        (epoch_id,),
    ).fetchall()
    event_of = {r["market_id"]: r["event_id"] for r in rows if r["event_id"]}
    out = {
        r["id"]: _Position(r, cluster_key(r["market_id"], event_of.get(r["market_id"])))
        for r in rows
    }
    for f in db.execute(
        """SELECT f.id, f.position_id, f.timestamp, f.shares, f.price, f.fee, o.action
           FROM fills f JOIN orders o ON o.id = f.order_ref ORDER BY f.id"""
    ):
        if f["position_id"] in out:
            out[f["position_id"]].fills.append(f)
    for s in db.execute("SELECT position_id, settled_at, payout_yes FROM settlements"):
        if (p := out.get(s["position_id"])) and s["settled_at"] is not None:
            p.settled_at, p.payout_yes = int(s["settled_at"]), float(s["payout_yes"])
    return list(out.values())


# --- when ----------------------------------------------------------------------------


@dataclass
class State:
    """Where an evidence epoch stands. Holds nothing about its result, except that
    the drawdown limit or the time already decided it."""

    epoch_id: int
    plan: str
    started_at: int
    ended_at: int | None
    status: str  # "not due", "due" or "void"
    events: int  # of the sample, entered so far
    events_needed: int
    open_events: int
    verdict: str | None = None  # decided without a calculation
    reason: str | None = None
    cutoff: int | None = None
    earliest: int | None = None  # possible read dates, while not due
    latest: int | None = None


def _day_end(t: int) -> int:
    return start_of_utc_day(t) + DAY


def _sample(positions: Iterable[_Position], limit: int, n: int) -> dict[str, int]:
    """The first n events entered before `limit`, and when, in order of their first
    BUY fill."""
    first: dict[str, tuple[int, int]] = {}
    for p in positions:
        if (b := p.first_buy()) and b[0] < limit:
            first[p.event] = min(b, first.get(p.event, b))
    return {e: first[e][0] for e in sorted(first, key=first.__getitem__)[:n]}


def _per_day(settings_json: str) -> float:
    try:
        return max(
            1.0, float(json.loads(settings_json)["autonomy.max_entries_per_day"])
        )
    except (ValueError, KeyError, TypeError):
        return 1.0


def _first_snapshot(db: sqlite3.Connection, epoch_id: int) -> int:
    """The id of the snapshot the epoch started with. One taken in the same second
    before it belongs to the account as it was (0: an epoch without that record)."""
    return int((start_account(db, epoch_id) or {}).get("snapshot_id", 0))


def _drawdown_at(
    db: sqlite3.Connection, first: int, start: int, end: int, plan: Plan
) -> int | None:
    """When the account first stood at the limit (rule 7)."""
    r = db.execute(
        """SELECT MIN(timestamp) FROM risk_snapshots WHERE mode = 'paper' AND valuation IS NOT NULL
             AND id >= ? AND timestamp >= ? AND timestamp < ? AND drawdown_current >= ?""",
        (first, start, end, plan.max_drawdown),
    ).fetchone()
    return None if r[0] is None else int(r[0])


def assess(db: sqlite3.Connection, epoch: sqlite3.Row, plan: Plan, now: int) -> State:
    start, ended = int(epoch["started_at"]), epoch["ended_at"]
    positions = _positions(db, int(epoch["id"]))
    limit = start + plan.max_days * DAY
    sample = _sample(positions, limit, plan.events)
    mine = [p for p in positions if p.event in sample]

    def open_events(t: int) -> int:
        return len({p.event for p in mine if p.at(t).open})  # rule 2

    s = State(
        epoch_id=int(epoch["id"]),
        plan=evidence_plan(epoch["settings_json"]) or "",
        started_at=start,
        ended_at=ended,
        status="not due",
        events=len(sample),
        events_needed=plan.events,
        open_events=open_events(now + 1),
    )
    minimum = _day_end(start + plan.min_days * DAY)
    enough = len(sample) >= plan.events
    cutoff: int | None = None
    if enough:
        last = list(sample.values())[-1]
        s.latest = max(minimum, _day_end(last + plan.settle_days * DAY))
        day = max(minimum, _day_end(last))
        while day <= now and day < s.latest and open_events(day):
            day += DAY
        s.earliest = day
        if day <= now:
            cutoff = day
    elif now >= limit:
        cutoff = limit
    else:
        days = -(-(plan.events - len(sample)) // _per_day(epoch["settings_json"]))
        s.earliest = max(minimum, _day_end(now) + int(days - 1) * DAY)
        s.latest = _day_end(limit - 1 + plan.settle_days * DAY)
        if s.earliest > limit:  # too few events can still be entered
            s.earliest = s.latest = limit
    until = min(cutoff or now + 1, ended if ended is not None else now + 1)
    hit = _drawdown_at(db, _first_snapshot(db, s.epoch_id), start, until, plan)
    if hit is not None:
        s.status, s.verdict, cutoff = "due", "not passed", hit
        s.reason = f"the drawdown limit of {plan.max_drawdown:.0%} was reached"
    elif ended is not None and (cutoff is None or ended < cutoff):
        s.status, cutoff = "void", None
        s.reason = f"it ended before the read: {epoch['end_reason'] or 'no reason'}"
    elif cutoff is not None:
        s.status = "due"
        if not enough:
            s.verdict = "not enough data"
            s.reason = f"{len(sample)} of {plan.events} events in {plan.max_days} days"
    s.cutoff = cutoff
    if s.status != "not due":
        s.earliest = s.latest = None
    return s


# --- what may stop the read ----------------------------------------------------------


def _anomalous(db: sqlite3.Connection) -> tuple[set[int], list[str]]:
    """Positions with an open anomaly, and the anomalies of no position. A P&L that
    differs from the fills is not here: that stops the read (`problem`)."""
    ids: set[int] = set()
    stray = []
    for a in find_anomalies(db):
        if a.kind in ("realized_pnl_mismatch", "resolution_conflict"):
            continue
        linked = {a.position_id} if a.position_id is not None else set()
        if not linked and a.order_ref is not None:
            linked = {
                r[0]
                for r in db.execute(
                    "SELECT position_id FROM fills WHERE order_ref = ? AND position_id IS NOT NULL",
                    (a.order_ref,),
                )
            }
        ids |= linked
        if not linked:
            stray.append(a.detail)
    for market in conflicted_markets(db):
        ids |= {
            r[0]
            for r in db.execute(
                "SELECT id FROM positions WHERE market_id = ?", (market,)
            )
        }
    return ids, stray


def _sampled(
    db: sqlite3.Connection, s: State, plan: Plan
) -> tuple[list[_Position], int]:
    """The positions the read counts and its cut-off. A later position on an event
    of the sample belongs to it (rule 4)."""
    assert s.cutoff is not None
    positions = _positions(db, s.epoch_id)
    sample = _sample(positions, s.started_at + plan.max_days * DAY, plan.events)
    return [
        p
        for p in positions
        if p.event in sample and (b := p.first_buy()) and b[0] < s.cutoff
    ], s.cutoff


def problem(db: sqlite3.Connection, s: State, plan: Plan) -> str | None:
    """Why the read cannot be made on this ledger, without a word on the result."""
    if s.verdict:
        return None
    anomalous, stray = _anomalous(db)
    if stray:
        return f"an open anomaly belongs to no position: {stray[0]}"
    for p in _positions(db, s.epoch_id):
        if p.first_buy() is None:
            return f"position #{p.id} has no recorded BUY fill"
    positions, cut = _sampled(db, s, plan)
    for p in positions:
        r, b = p.row, p.at(cut)
        if r["status"] == "open" or p.id in anomalous:
            continue
        if b.open and int(r["closed_at"] or 0) >= cut:
            continue  # closed after the cut-off
        gross = b.received - b.paid - float(r["realized_pnl"] or 0)
        fees = b.buy_fees + b.sell_fees - float(r["fees"] or 0)
        if abs(gross) > PNL_EPS or abs(fees) > PNL_EPS:
            return f"position #{p.id}: its P&L or fees differ from its fills and settlement"
    return None


def records_hash(db: sqlite3.Connection, s: State) -> str:
    """The fills and settlements before the cut-off that the epoch rests on, to tell
    whether a repair changed them or only what is derived from them."""
    out = [
        (
            p.id,
            p.event,
            [tuple(f) for f in p.fills if f["timestamp"] < (s.cutoff or 0)],
            (
                (p.settled_at, p.payout_yes)
                if p.settled_at is not None and p.settled_at < (s.cutoff or 0)
                else None
            ),
        )
        for p in _positions(db, s.epoch_id)
        if any(f["timestamp"] < (s.cutoff or 0) for f in p.fills)
    ]
    return hashlib.sha256(json.dumps(out).encode()).hexdigest()


# --- the calculation -----------------------------------------------------------------


@dataclass
class Row:
    """One position of the read."""

    event: str
    pnl: float
    cost: float


def _net_return(rows: list[Row]) -> float | None:
    cost = sum(r.cost for r in rows)
    return sum(r.pnl for r in rows) / cost if cost else None


def _figures(rows: list[Row]) -> dict[str, Any]:
    return {
        "events": len({r.event for r in rows}),
        "positions": len(rows),
        "net_pnl": sum(r.pnl for r in rows),
        "cost": sum(r.cost for r in rows),
        "net_return": _net_return(rows),
    }


def _row(p: _Position, cut: int, anomalous: set[int]) -> Row:
    b = p.at(cut)
    lost = b.fee_unknown or p.id in anomalous  # rule 6
    return Row(p.event, -b.cost if lost else b.net, b.cost)


def open_holdout(
    positions: list[_Position], cut: int, anomalous: set[int]
) -> list[Row]:
    return [_row(p, cut, anomalous) for p in positions]


CONDITIONS = (
    "Lower end of the interval of net return, main sample",
    "Net return, main sample",
    "Largest drawdown",
    "Net return, holdout",
)


def _conditions(
    plan: Plan, given: list[tuple[float | None, bool | None]]
) -> list[dict[str, Any]]:
    limits = (
        "above 0%",
        f"at least {plan.min_return:.0%}",
        f"below {plan.max_drawdown:.0%}",
        "above 0%",
    )
    return [
        {"n": i, "name": name, "value": value, "limit": limit, "ok": ok}
        for i, (name, limit, (value, ok)) in enumerate(
            zip(CONDITIONS, limits, given, strict=True), 1
        )
    ]


def judge(
    main: list[Row], holdout: Callable[[], list[Row]], drawdown: float, plan: Plan
) -> dict[str, Any]:
    """The four conditions (plan §5). `holdout` is called only when the first three
    hold."""
    ci = bootstrap_interval(
        ((r.event, r.pnl, r.cost) for r in main),
        iterations=plan.draws,
        seed=plan.seed,
        level=plan.level,
    )
    ret = _net_return(main)
    first = [
        (ci[0] if ci else None, ci is not None and ci[0] > 0),
        (ret, ret is not None and ret >= plan.min_return),
        (drawdown, drawdown < plan.max_drawdown),
    ]
    held = None
    last: tuple[float | None, bool | None] = (None, None)
    if all(ok for _, ok in first):
        held = _figures(holdout())
        h = held["net_return"]
        last = (h, h is not None and h > 0)
    return {
        "verdict": "passed" if last[1] else "not passed",
        "conditions": _conditions(plan, [*first, last]),
        "interval": list(ci) if ci else None,
        "level": plan.level,
        "main": _figures(main),
        "holdout": held,
    }


def _outcomes(db: sqlite3.Connection, cut: int) -> dict[str, float]:
    """What a YES share of each market paid, by the first record before `cut`."""
    out: dict[str, float] = {}
    for e in events(db, RESOLUTION):
        paid = resolution_payout(e["payload"])
        if e["timestamp"] < cut and paid is not None:
            out.setdefault(e["market_id"], paid)
    return out


def _beside(
    db: sqlite3.Connection, main: list[_Position], cut: int, anomalous: set[int]
) -> dict[str, Any]:
    """Figures that decide nothing. Of the main sample only: they must not show
    anything of a closed holdout."""
    rows = [(p, _row(p, cut, anomalous), p.at(cut)) for p in main]
    waiting = {p.event for p, _, b in rows if b.open}
    paid = _outcomes(db, cut)
    model, market = [], []
    by_category: dict[str, list[Row]] = {}
    for p, r, _ in rows:
        by_category.setdefault(p.row["category"] or "unknown", []).append(r)
        settled = p.settled_at is not None and p.settled_at < cut
        yes = p.payout_yes if settled else paid.get(p.row["market_id"])
        m, k = p.row["model_prob_at_entry"], p.row["market_prob_at_entry"]
        if yes in (0, 1) and m is not None and k is not None:
            model.append(Forecast(m, int(yes or 0)))
            market.append(Forecast(k, int(yes or 0)))
    total = sum(r.pnl for _, r, _ in rows)
    categories = [
        {
            "category": name,
            **_figures(rs),
            # Of the summed net P&L; it says nothing when that is not positive.
            "share": sum(r.pnl for r in rs) / total if total > 0 else None,
        }
        for name, rs in by_category.items()
    ]
    categories.sort(key=lambda x: (-x["net_pnl"], x["category"]))
    bm, bk = brier_score(model), brier_score(market)
    return {
        "unresolved_events": len(waiting),
        "without_unresolved": _figures(
            [r for p, r, _ in rows if p.event not in waiting]
        ),
        "counted_as_loss": {
            "fee_unknown": sum(b.fee_unknown for _, _, b in rows),
            "anomaly": sum(p.id in anomalous and not b.fee_unknown for p, _, b in rows),
        },
        "scored_positions": len(model),
        "brier_model": bm,
        "brier_market": bk,
        "skill": skill_score(bm, bk),
        "categories": categories,
    }


def days_without_run(db: sqlite3.Connection, start: int, end: int) -> int:
    """UTC days from `start` on, up to but not including the one `end` is in,
    without a cycle."""
    ran = {
        start_of_utc_day(r[0])
        for r in db.execute(
            "SELECT started_at FROM runs WHERE started_at >= ? AND started_at < ?",
            (start, end),
        )
    }
    days = range(start_of_utc_day(start), start_of_utc_day(end), DAY)
    return sum(d not in ran for d in days)


def budget_changes(
    db: sqlite3.Connection, epoch_id: int, end: int
) -> list[dict[str, Any]]:
    return [
        {"at": e["timestamp"], "changed": e["payload"].get("changed")}
        for e in events(db, "RESEARCH_BUDGET_CHANGED")
        if e["payload"].get("epoch_id") == epoch_id and e["timestamp"] < end
    ]


def _operations(db: sqlite3.Connection, s: State, cut: int) -> dict[str, Any]:
    def n(what: str, table: str, where: str, at: str) -> int:
        r = db.execute(
            f"SELECT {what} FROM {table} WHERE {where} AND {at} >= ? AND {at} < ?",
            (s.started_at, cut),
        )
        return int(r.fetchone()[0] or 0)

    def failed(where: str) -> int:
        return n("COUNT(*)", "research_usage", where, "created_at")

    refused: Counter[str] = Counter()
    for d in db.execute(
        """SELECT status, blocked FROM autonomy_decisions WHERE kind = 'entry' AND epoch_id = ?
             AND created_at < ? AND status NOT IN ('filled', 'partial')""",
        (s.epoch_id, cut),
    ):
        refused["blocked" if d["blocked"] else d["status"]] += 1
    return {
        "not_filled": dict(refused),
        # Refused since v4.1; one here comes from another pmbot or an edited ledger.
        "manual_orders": n(
            "COUNT(*)",
            "orders",
            "mode = 'paper' AND source != 'runtime' AND filled_shares > 0",
            "created_at",
        ),
        "days_without_run": days_without_run(db, s.started_at, cut),
        "budget_changes": budget_changes(db, s.epoch_id, cut),
        "research": {
            "failed": failed("error IS NOT NULL"),
            "failed_provider_busy": failed("error LIKE 'ProviderBusy:%'"),
            "not_started": n(
                "SUM(json_extract(payload, '$.not_started'))",
                "audit_log",
                "type = 'PROVIDER_BUSY'",
                "timestamp",
            ),
        },
    }


def compute(db: sqlite3.Connection, s: State, plan: Plan) -> dict[str, Any]:
    """The read. Call it once `problem` finds none."""
    assert s.cutoff is not None
    cut = s.cutoff
    # The snapshot that ended the epoch counts, although it is the cut-off itself.
    drawdown = float(
        db.execute(
            """SELECT MAX(drawdown_current) FROM risk_snapshots WHERE mode = 'paper'
                 AND valuation IS NOT NULL AND id >= ? AND timestamp >= ? AND (timestamp < ? OR (? AND timestamp = ?))""",
            (
                _first_snapshot(db, s.epoch_id),
                s.started_at,
                cut,
                s.verdict == "not passed",
                cut,
            ),
        ).fetchone()[0]
        or 0
    )
    if s.verdict:
        given: list[tuple[float | None, bool | None]] = [(None, None)] * 4
        given[2] = (drawdown, drawdown < plan.max_drawdown)
        result: dict[str, Any] = {
            "verdict": s.verdict,
            "conditions": _conditions(plan, given),
        }
    else:
        anomalous, _ = _anomalous(db)
        positions, _ = _sampled(db, s, plan)
        main: list[_Position] = []
        held: list[_Position] = []
        for p in positions:
            event_id = p.event.partition(":")[2]  # rule 3
            (held if in_holdout(event_id, plan) else main).append(p)
        result = judge(
            [_row(p, cut, anomalous) for p in main],
            lambda: open_holdout(held, cut, anomalous),
            drawdown,
            plan,
        )
        result |= _beside(db, main, cut, anomalous)
    return {
        "reason": s.reason,
        "cutoff": cut,
        "events": s.events,
        "start": start_account(db, s.epoch_id),
        **result,
        **_operations(db, s, cut),
    }


# --- the epochs ----------------------------------------------------------------------


def evidence_epochs(db: sqlite3.Connection) -> list[sqlite3.Row]:
    return [
        e
        for e in db.execute("SELECT * FROM autonomy_epochs ORDER BY id")
        if evidence_plan(e["settings_json"])
    ]
