"""Paired A/B evaluation of research.mode (`pmbot backtest --mode ab`; roadmap
v0.9 §8 and §9).

The unit is a pair: the two reports of one sampled market, one per mode, made
together (research/ab.py). A pair is scored only when:
- both arms exist and are valid (a roles report must be complete);
- both forecasts were made before the close, the event and the scheduled end
  (the point-in-time rules of eval/forecast.classify), and the market resolved;
- it was made under the current prompt and policy hashes. Pairs made under other
  hashes are counted apart, never pooled.

The metrics are paired differences, roles − single (negative = roles better),
with a 95% interval from a bootstrap that resamples whole markets.

This report does not decide anything. Changing the default follows the rule
written in roadmap §9: uncertainty, coverage, category coverage, outcome
balance, stability, cost and no peeking."""

from __future__ import annotations

import math
import random
import sqlite3
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from ..db import now_sec
from .forecast import (
    BOOTSTRAP_ITERATIONS,
    BOOTSTRAP_SEED,
    LOG_LOSS_EPS,
    MIN_BUCKET,
    MIN_SAMPLE,
    CalibrationBucket,
    ForecastRecord,
    calibration_table,
    load_forecasts,
)

MODES = ("single", "roles")


@dataclass
class Pair:
    pair_id: int
    market_id: str
    slug: str | None
    created_at: int
    category: str | None
    single: ForecastRecord | None
    roles: ForecastRecord | None
    status: str = (
        "unscored"  # scored | missing_arm | unresolved | split | not_point_in_time | other_hashes
    )

    @property
    def outcome(self) -> int | None:
        r = self.single or self.roles
        return r.outcome if r else None

    def brier_diff(self) -> float:
        assert self.single and self.roles and self.outcome is not None
        y = self.outcome
        return (self.roles.p - y) ** 2 - (self.single.p - y) ** 2

    def log_loss_diff(self) -> float:
        assert self.single and self.roles and self.outcome is not None
        return _ll(self.roles.p, self.outcome) - _ll(self.single.p, self.outcome)

    def complexity(self) -> str:
        """Resolution complexity: flags of medium or high severity the resolution
        analyst raised on this market (the roles arm; both arms share it)."""
        flags = self.roles.resolution_flags if self.roles else []
        n = sum(1 for f in flags if f.get("severity") in ("medium", "high"))
        return "0" if n == 0 else "1" if n == 1 else "2+"


def _ll(p: float, y: int) -> float:
    p = min(1 - LOG_LOSS_EPS, max(LOG_LOSS_EPS, p))
    return -math.log(p if y else 1 - p)


@dataclass
class DiffStat:
    n: int
    mean: float | None
    ci: tuple[float, float] | None


@dataclass
class ArmStats:
    mode: str
    sampled: int
    valid: int
    coverage: float | None
    calibration: list[CalibrationBucket]
    reports_with_usage: int
    llm_calls: float | None  # per forecast
    web_searches: float | None
    input_tokens: float | None
    output_tokens: float | None


@dataclass
class GroupRow:
    dimension: str
    key: str
    n: int
    brier_diff: float | None
    low_n: bool


@dataclass
class AbRead:
    id: int
    created_at: int
    window_days: float
    scored_pairs: int
    brier_diff: float | None
    brier_ci: tuple[float, float] | None
    log_loss_diff: float | None
    log_loss_ci: tuple[float, float] | None

    @property
    def favours_roles(self) -> bool:
        """The line of §9.1: the Brier CI excludes 0 in favour of roles and the
        log-loss CI does not show roles worse."""
        return (
            self.brier_ci is not None
            and self.brier_ci[1] < 0
            and not (self.log_loss_ci is not None and self.log_loss_ci[0] > 0)
        )


@dataclass
class AbEvaluation:
    window_days: float
    current_hashes: tuple[str | None, ...]
    sampled_pairs: int
    scored_pairs: int
    missing_arm: int
    unresolved: int
    split: int  # paid 0.5 a share: nobody won, so no score
    not_point_in_time: int
    other_hashes: dict[str, int]
    brier: DiffStat
    log_loss: DiffStat
    yes: int
    no: int
    first_half: DiffStat
    second_half: DiffStat
    arms: dict[str, ArmStats]
    breakdowns: list[GroupRow]
    noise_floor: bool
    warnings: list[str] = field(default_factory=list)
    pairs: list[Pair] = field(default_factory=list)
    # Recorded reads (§9.7) under the current hashes, oldest first, and when the
    # next one may be recorded.
    reads: list[AbRead] = field(default_factory=list)
    next_read_at: int | None = None
    recorded: AbRead | None = None


def current_hashes() -> tuple[str | None, ...]:
    from ..history.versions import role_hashes

    h = role_hashes()
    return (
        h["researcher"],
        h["researcher"],
        h["resolution"],
        h["adversarial"],
        h["policy"],
    )


def pair_key(p: Pair) -> tuple[str | None, ...]:
    s = p.single.hash_key if p.single else (None,)
    r = p.roles.hash_key if p.roles else (None, None, None, None)
    return tuple(s[:1]) + tuple(r[:4])


def build_pairs(recs: list[ForecastRecord]) -> list[Pair]:
    by_pair: dict[int, list[ForecastRecord]] = {}
    for r in recs:
        if r.ab_pair is not None:
            by_pair.setdefault(r.ab_pair, []).append(r)
    out = []
    for pid, rs in sorted(by_pair.items()):
        primary = next((r for r in rs if not r.shadow), rs[0])
        arms = {r.research_mode: r for r in rs}
        out.append(
            Pair(
                pair_id=pid,
                market_id=primary.market_id,
                slug=primary.slug,
                created_at=primary.created_at,
                category=primary.category,
                single=arms.get("single"),
                roles=arms.get("roles"),
            )
        )
    return out


def _valid(r: ForecastRecord | None) -> bool:
    return r is not None and (r.research_mode == "single" or r.complete)


def classify_pair(p: Pair, current: tuple[str | None, ...]) -> str:
    if not (_valid(p.single) and _valid(p.roles)):
        return "missing_arm"
    assert p.single and p.roles
    statuses = {p.single.status, p.roles.status}
    if statuses - {"resolved", "unresolved", "split"}:
        return "not_point_in_time"
    if "split" in statuses:
        return "split"
    if p.outcome is None or "unresolved" in statuses:
        return "unresolved"
    if pair_key(p) != current:
        return "other_hashes"
    return "scored"


def paired_bootstrap(
    pairs: list[Pair],
    stat: Callable[[list[Pair]], float | None],
    *,
    iterations: int = BOOTSTRAP_ITERATIONS,
    seed: int = BOOTSTRAP_SEED,
) -> tuple[float, float] | None:
    """95% percentile interval resampling whole markets (a market sampled twice
    is one cluster)."""
    groups: dict[str, list[Pair]] = {}
    for p in pairs:
        groups.setdefault(p.market_id, []).append(p)
    keys = sorted(groups)
    if len(keys) < 2:
        return None
    rng = random.Random(seed)
    vals = []
    for _ in range(iterations):
        v = stat([p for k in rng.choices(keys, k=len(keys)) for p in groups[k]])
        if v is not None:
            vals.append(v)
    if len(vals) < iterations // 2:
        return None
    vals.sort()
    return (
        vals[int(0.025 * len(vals))],
        vals[min(len(vals) - 1, int(0.975 * len(vals)))],
    )


def _mean(xs: list[float]) -> float | None:
    return sum(xs) / len(xs) if xs else None


def _diff(pairs: list[Pair], f: Callable[[Pair], float]) -> DiffStat:
    return DiffStat(
        len(pairs),
        _mean([f(p) for p in pairs]),
        paired_bootstrap(pairs, lambda s: _mean([f(p) for p in s])),
    )


def _usage(db: sqlite3.Connection, ids: list[int]) -> dict[str, Any]:
    """Average usage per forecast over the reports that recorded it."""
    if not ids:
        return {"n": 0}
    q = ",".join("?" * len(ids))
    r = db.execute(
        f"""SELECT COUNT(*), AVG(llm_calls), AVG(web_searches), AVG(input_tokens), AVG(output_tokens)
            FROM research_usage WHERE report_id IN ({q})""",
        ids,
    ).fetchone()
    return {"n": int(r[0]), "calls": r[1], "searches": r[2], "in": r[3], "out": r[4]}


def _arm(
    db: sqlite3.Connection, mode: str, pairs: list[Pair], scored: list[Pair]
) -> ArmStats:
    recs = [getattr(p, mode) for p in pairs]
    valid = sum(1 for r in recs if _valid(r))
    u = _usage(db, [r.report_id for r in recs if r is not None])
    return ArmStats(
        mode=mode,
        sampled=len(pairs),
        valid=valid,
        coverage=valid / len(pairs) if pairs else None,
        calibration=calibration_table([getattr(p, mode) for p in scored]),
        reports_with_usage=u["n"],
        llm_calls=u.get("calls"),
        web_searches=u.get("searches"),
        input_tokens=u.get("in"),
        output_tokens=u.get("out"),
    )


def _groups(scored: list[Pair]) -> list[GroupRow]:
    rows: list[GroupRow] = []
    for dim, key in (
        ("category", lambda p: p.category or "unknown"),
        ("resolution complexity", Pair.complexity),
    ):
        buckets: dict[str, list[Pair]] = {}
        for p in scored:
            buckets.setdefault(key(p), []).append(p)
        for k, ps in sorted(buckets.items()):
            rows.append(
                GroupRow(
                    dim,
                    k,
                    len(ps),
                    _mean([p.brier_diff() for p in ps]),
                    len(ps) < MIN_BUCKET,
                )
            )
    return rows


def _policy_display_only() -> bool:
    from ..research.role_policy import POLICY

    return all(e.effect == "display_only" for e in POLICY.values())


def evaluate_ab(db: sqlite3.Connection, *, days: float) -> AbEvaluation:
    since = int(now_sec() - days * 86_400)
    pairs = build_pairs(load_forecasts(db, since=since, include_shadows=True))
    current = current_hashes()
    other: dict[str, int] = {}
    for p in pairs:
        p.status = classify_pair(p, current)
        if p.status == "other_hashes":
            k = "/".join(h or "-" for h in pair_key(p))
            other[k] = other.get(k, 0) + 1
    scored = sorted(
        (p for p in pairs if p.status == "scored"), key=lambda p: p.created_at
    )
    half = len(scored) // 2
    count = {
        s: sum(1 for p in pairs if p.status == s)
        for s in ("missing_arm", "unresolved", "split", "not_point_in_time")
    }
    ev = AbEvaluation(
        window_days=days,
        current_hashes=current,
        sampled_pairs=len(pairs),
        scored_pairs=len(scored),
        missing_arm=count["missing_arm"],
        unresolved=count["unresolved"],
        split=count["split"],
        not_point_in_time=count["not_point_in_time"],
        other_hashes=other,
        brier=_diff(scored, Pair.brier_diff),
        log_loss=_diff(scored, Pair.log_loss_diff),
        yes=sum(1 for p in scored if p.outcome == 1),
        no=sum(1 for p in scored if p.outcome == 0),
        first_half=_diff(scored[:half], Pair.brier_diff),
        second_half=_diff(scored[half:], Pair.brier_diff),
        arms={m: _arm(db, m, pairs, scored) for m in MODES},
        breakdowns=_groups(scored),
        noise_floor=_policy_display_only(),
        pairs=pairs,
    )
    ev.reads = load_reads(db, current)
    ev.next_read_at = next_read_at(db)
    ev.warnings = ab_warnings(ev)
    return ev


def hash_text(key: tuple[str | None, ...]) -> str:
    return "/".join(h or "-" for h in key)


def _ci(lo: Any, hi: Any) -> tuple[float, float] | None:
    return None if lo is None or hi is None else (float(lo), float(hi))


def load_reads(db: sqlite3.Connection, current: tuple[str | None, ...]) -> list[AbRead]:
    """Recorded reads under `current` hashes, oldest first. Reads under other
    hashes measured another experiment and are not shown with these."""
    rows = db.execute(
        "SELECT * FROM ab_reads WHERE hash_key = ? ORDER BY created_at, id",
        (hash_text(current),),
    ).fetchall()
    return [
        AbRead(
            id=r["id"],
            created_at=r["created_at"],
            window_days=r["window_days"],
            scored_pairs=r["scored_pairs"],
            brier_diff=r["brier_diff"],
            brier_ci=_ci(r["brier_ci_low"], r["brier_ci_high"]),
            log_loss_diff=r["log_loss_diff"],
            log_loss_ci=_ci(r["log_loss_ci_low"], r["log_loss_ci_high"]),
        )
        for r in rows
    ]


def next_read_at(db: sqlite3.Connection) -> int | None:
    """When the next read may be recorded (None: now). One per
    research.ab_read_every_days, whatever the hashes: the schedule is fixed in
    advance, not reset by a prompt change."""
    from ..utils.bot_config import num_setting

    r = db.execute("SELECT MAX(created_at) FROM ab_reads").fetchone()
    if not r or r[0] is None:
        return None
    due = int(r[0] + num_setting("research.ab_read_every_days") * 86_400)
    return due if due > now_sec() else None


def record_read(db: sqlite3.Connection, ev: AbEvaluation) -> AbRead:
    """Keep this evaluation as a fixed read. The caller checks next_read_at."""
    import json

    b, ll = ev.brier, ev.log_loss
    summary = {
        "sampled_pairs": ev.sampled_pairs,
        "yes": ev.yes,
        "no": ev.no,
        "first_half": ev.first_half.mean,
        "second_half": ev.second_half.mean,
        "coverage": {m: a.coverage for m, a in ev.arms.items()},
        "llm_calls_per_forecast": {m: a.llm_calls for m, a in ev.arms.items()},
        "noise_floor": ev.noise_floor,
    }
    cur = db.execute(
        """INSERT INTO ab_reads (created_at, window_days, hash_key, scored_pairs, brier_diff, brier_ci_low,
             brier_ci_high, log_loss_diff, log_loss_ci_low, log_loss_ci_high, summary_json)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
        (
            now_sec(),
            ev.window_days,
            hash_text(ev.current_hashes),
            ev.scored_pairs,
            b.mean,
            b.ci[0] if b.ci else None,
            b.ci[1] if b.ci else None,
            ll.mean,
            ll.ci[0] if ll.ci else None,
            ll.ci[1] if ll.ci else None,
            json.dumps(summary),
        ),
    )
    db.commit()
    ev.reads = load_reads(db, ev.current_hashes)
    ev.recorded = ev.reads[-1]
    ev.next_read_at = next_read_at(db)
    assert ev.recorded.id == cur.lastrowid
    return ev.recorded


def reads_summary(reads: list[AbRead]) -> dict[str, Any]:
    """§9.7 and §9.5 over the recorded reads: how many crossed the §9.1 line, and
    whether the direction of the difference held across them."""
    signs = {r.brier_diff > 0 for r in reads if r.brier_diff not in (None, 0)}
    return {
        "reads": len(reads),
        "crossed": sum(1 for r in reads if r.favours_roles),
        "consistent_direction": None if not signs else len(signs) == 1,
        "latest_crossed": bool(reads) and reads[-1].favours_roles,
    }


def ab_warnings(ev: AbEvaluation) -> list[str]:
    w: list[str] = []
    if ev.sampled_pairs == 0:
        w.append(
            "No A/B pairs yet: set research.ab_fraction above 0 to sample research runs."
        )
        return w
    if ev.scored_pairs < MIN_SAMPLE:
        w.append(
            f"Only {ev.scored_pairs} scored pair(s): too few to conclude anything (need {MIN_SAMPLE}+, "
            "and the roadmap §9 criteria). Treat every number below as anecdotal."
        )
    if ev.noise_floor:
        w.append(
            "Every policy entry is display_only and both arms use the same researcher prompt: the "
            "difference measures run-to-run noise of the researcher (the noise floor), not an effect of the roles."
        )
    if ev.other_hashes:
        w.append(
            f"{sum(ev.other_hashes.values())} pair(s) made under other prompt or policy hashes are not "
            "scored (listed in --json under other_hashes)."
        )
    if ev.scored_pairs and min(ev.yes, ev.no) < MIN_BUCKET:
        w.append(
            f"Outcomes are unbalanced ({ev.yes} YES, {ev.no} NO): a difference may be one outcome class."
        )
    if ev.missing_arm:
        w.append(
            f"{ev.missing_arm} pair(s) have a missing or incomplete arm: counted against coverage, not scored."
        )
    s = reads_summary(ev.reads)
    if s["crossed"] == 1 and len(ev.reads) == 1:
        w.append(
            "Only one recorded read crosses the §9.1 line: a single read does not count (§9.7)."
        )
    if s["consistent_direction"] is False:
        w.append(
            "The recorded reads disagree on the direction of the difference (§9.5)."
        )
    w.append(
        "Only recorded reads (--record, one per research.ab_read_every_days) count toward §9; "
        "any other run is an interim look."
    )
    w.append(
        "This report does not decide: changing the default follows the rule in roadmap §9."
    )
    return w


CSV_COLUMNS = [
    "pair_id",
    "market_id",
    "slug",
    "created_at",
    "category",
    "status",
    "outcome",
    "p_single",
    "p_roles",
    "roles_complete",
    "brier_diff",
    "log_loss_diff",
    "complexity",
]


def csv_rows(ev: AbEvaluation) -> list[list[Any]]:
    out = []
    for p in ev.pairs:
        scored = p.status == "scored"
        out.append(
            [
                p.pair_id,
                p.market_id,
                p.slug,
                p.created_at,
                p.category,
                p.status,
                p.outcome,
                p.single.p if p.single else "",
                p.roles.p if p.roles else "",
                p.roles.complete if p.roles else "",
                round(p.brier_diff(), 6) if scored else "",
                round(p.log_loss_diff(), 6) if scored else "",
                p.complexity() if p.roles else "",
            ]
        )
    return out
