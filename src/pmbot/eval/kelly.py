"""Kelly backtest (`pmbot backtest --mode kelly`): how would each sizing policy have
grown one bankroll, replaying pmbot's recorded decisions on the order books
recorded with them?

Inputs, all point in time:
- DECISION events: the model probability and range, the recorded multiplier and
  its reasons, the liquidity haircut and the risk settings in force, and the id
  of the order-book snapshot taken for that decision;
- the snapshot's ask levels for YES and NO (`history.book_levels` per side);
- RESOLUTION events: the verified outcome and the actual close time.

A decision enters the replay only when all of these hold:
- the market has a verified outcome (otherwise the decision counts as open);
- it was made before the market closed, before the event started, with a
  pre-event timing status, and its data predates it (`pit_ok`);
- the recorded liquidity and sanity gates passed (market-level gates; the gates
  that depend on size are re-applied by the sizing itself);
- evidence was not grade D (pmbot does not offer those trades);
- its snapshot holds asks for at least one side.

Replay: decisions and resolutions in time order, one bankroll per policy. Each
policy sizes on the cash it has at that moment, walking the recorded asks
(`kelly_on_books`, with the recorded max position and minimum edge). One
position per market and policy; a market already held is not added to. Held to
resolution: exits are a separate study (review observations). Net of the taker
fee schedule recorded with the decision; a decision recorded without one is
replayed gross (`NO_FEES`) and counted in a warning. The `pmbot` policy also
keeps the recorded per-order caps and minimum order size, so it repeats the size
pmbot gave.

By source: `analyze` (cli, agent) and the runtime (roadmap v0.11.1 §8.2) are also
replayed apart, each on a bankroll of its own.

Not modelled: the mandate's per-order caps for the other policies, its daily loss limit, the drawdown
circuit breaker, correlation between markets of one event, queue position and
latency (pmbot is assumed the only taker on the recorded book), and depth past
the levels recorded. Small samples prove nothing: see MIN_SAMPLE."""

from __future__ import annotations

import math
import sqlite3
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from datetime import datetime
from pathlib import Path
from typing import Any

from ..db.schema import resolution_payout
from ..history.store import DECISION, RESOLUTION, books_dir, events, read_snapshot_file
from ..polymarket.types import NO_FEES, BookLevel, FeeParams
from ..risk.kelly import KellyResult, kelly_on_books
from ..trading.execution import walk_buy
from ..trading.fees import fee_per_share, fill_fee
from ..utils.bot_config import num_setting

MIN_SAMPLE = 30  # resolved bets per policy below which nothing is concluded
FLAT_STAKE_PCT = 0.02
_PRE_EVENT = frozenset({"PRE_EVENT", "OPEN_WINDOW", "TIMING_UNKNOWN"})
_MARKET_GATES = ("liquidity", "sanity")


@dataclass(frozen=True)
class Policy:
    name: str
    description: str


POLICIES = (
    Policy(
        "pmbot",
        "as pmbot sizes: the recorded multiplier (half, or quarter when uncertain) and per-order caps",
    ),
    Policy("full", "full Kelly"),
    Policy("half", "half Kelly, whatever the uncertainty"),
    Policy("quarter", "quarter Kelly"),
    Policy(
        "range-low",
        "recorded multiplier, at the unfavourable end of the probability range",
    ),
    Policy(
        "flat-2%",
        "a flat 2% of the starting bankroll per bet, same side and price bound",
    ),
)


@dataclass
class Decision:
    event_id: int
    at: int
    market_id: str
    slug: str | None
    category: str | None
    q: float
    p_low: float | None
    p_high: float | None
    multiplier: float
    haircut: float
    max_position_pct: float
    min_edge: float
    yes_asks: list[BookLevel] | None
    no_asks: list[BookLevel] | None
    # Levels the snapshot did not keep, per side: sizing may stop short of them.
    hidden_depth: dict[str, bool]
    payout_yes: float | None
    closed_at: int | None
    source: str = "cli"
    fee: FeeParams | None = None  # None: not recorded, replayed gross
    # The size limits pmbot applied, where recorded.
    max_order_shares: float | None = None
    max_order_notional: float | None = None
    min_order_size: float | None = None


@dataclass
class Bet:
    policy: str
    decision_event_id: int
    market_id: str
    slug: str | None
    opened_at: int
    side: str
    shares: float
    cost: float  # with the taker fee, where the decision recorded a schedule
    vwap: float
    bankroll_at_entry: float
    depth_truncated: bool
    payout_yes: float | None = None
    closed_at: int | None = None
    source: str = "cli"

    @property
    def payout_held(self) -> float | None:
        """What one share of the side held paid (0.5: a split, not a win)."""
        if self.payout_yes is None:
            return None
        return self.payout_yes if self.side == "yes" else 1 - self.payout_yes

    @property
    def won(self) -> bool | None:
        if self.payout_yes is None:
            return None
        return (self.payout_held or 0.0) > 0.5

    @property
    def pnl(self) -> float | None:
        if self.payout_held is None:
            return None
        return self.shares * self.payout_held - self.cost


@dataclass
class PolicyResult:
    policy: Policy
    start: float
    bets: list[Bet] = field(default_factory=list)
    skipped: int = 0  # decisions this policy sized at zero
    cash: float = 0.0
    max_drawdown: float = 0.0  # fraction of the running peak, equity at cost

    @property
    def resolved(self) -> list[Bet]:
        return [b for b in self.bets if b.won is not None]

    @property
    def open_cost(self) -> float:
        return sum(b.cost for b in self.bets if b.won is None)

    @property
    def equity(self) -> float:
        """Cash plus open positions at cost: nothing is marked to market."""
        return self.cash + self.open_cost

    @property
    def pnl(self) -> float:
        return sum(b.pnl or 0.0 for b in self.resolved)

    @property
    def staked(self) -> float:
        return sum(b.cost for b in self.resolved)

    @property
    def roi(self) -> float | None:
        return self.pnl / self.staked if self.staked > 0 else None

    @property
    def log_growth(self) -> float | None:
        if self.start <= 0 or self.equity <= 0:
            return None
        return math.log(self.equity / self.start)

    @property
    def wins(self) -> int:
        return sum(1 for b in self.resolved if b.won)

    @property
    def depth_truncated(self) -> int:
        return sum(1 for b in self.bets if b.depth_truncated)


@dataclass
class SourceBreakdown:
    """The `pmbot` policy on one source's decisions, with its own bankroll."""

    source: str
    decisions: int
    markets: int
    result: PolicyResult


@dataclass
class KellyBacktest:
    start_bankroll: float
    decisions: int  # replayed
    resolved_markets: int
    markets: int  # distinct markets among the replayed decisions
    excluded: dict[str, int]
    results: list[PolicyResult]
    by_source: list[SourceBreakdown] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)


def _ts(iso: Any) -> int | None:
    if not iso:
        return None
    try:
        return int(datetime.fromisoformat(str(iso).replace("Z", "+00:00")).timestamp())
    except ValueError:
        return None


def _levels(raw: Any) -> list[BookLevel] | None:
    if not isinstance(raw, list):
        return None
    out = []
    for lv in raw:
        try:
            p, s = float(lv[0]), float(lv[1])
        except (TypeError, ValueError, IndexError):
            continue
        if 0 < p < 1 and s > 0:
            out.append(BookLevel(p, s))
    return out or None


class _Snapshots:
    """Snapshot records by id, reading each day's file once."""

    def __init__(self, root: Path) -> None:
        self.root = root
        self.by_id: dict[str, dict[str, Any]] = {}
        self.read_days: set[str] = set()

    def get(self, snapshot_id: str) -> dict[str, Any] | None:
        day = snapshot_id[:8]
        if len(day) != 8 or not day.isdigit():
            return None
        if day not in self.read_days:
            self.read_days.add(day)
            path = self.root / f"{day[:4]}-{day[4:6]}-{day[6:]}.jsonl"
            for rec in read_snapshot_file(path).records:
                sid = rec.get("snapshot_id")
                if isinstance(sid, str):
                    self.by_id[sid] = rec
        return self.by_id.get(snapshot_id)


def _setting(cfg: dict[str, Any], key: str) -> float:
    v = cfg.get(key)
    return (
        float(v)
        if isinstance(v, (int, float)) and not isinstance(v, bool)
        else num_setting(key)
    )


def _number(v: Any) -> float | None:
    return float(v) if isinstance(v, (int, float)) and not isinstance(v, bool) else None


def _fee(raw: Any) -> FeeParams | None:
    try:
        return FeeParams.from_json(raw) if isinstance(raw, dict) else None
    except (KeyError, TypeError, ValueError):
        return None


def _exclusion(p: dict[str, Any], closed_at: int | None, at: int) -> str | None:
    if not p.get("pit_ok", True):
        return "data after the decision"
    if closed_at is not None and at >= closed_at:
        return "made after the market closed"
    timing = p.get("timing") or {}
    start = _ts((p.get("market") or {}).get("event_start"))
    if (start is not None and at >= start) or (
        timing.get("status") is not None and timing.get("status") not in _PRE_EVENT
    ):
        return "not pre-event"
    gate = p.get("risk_gate") or {}
    failed = {f.get("name") for f in gate.get("failed") or []}
    if failed & set(_MARKET_GATES):
        return "liquidity or sanity gate failed"
    k = p.get("kelly") or {}
    if any(r == "evidence D" for r in k.get("multiplier_reasons") or []):
        return "evidence grade D"
    if not isinstance(p.get("model_prob"), (int, float)):
        return "no model probability"
    return None


def load_decisions(
    db: sqlite3.Connection,
    *,
    since: int | None = None,
    category: str | None = None,
    snapshots_root: Path | None = None,
) -> tuple[list[Decision], dict[str, int]]:
    """Replayable decisions, oldest first, and how many were left out, by reason."""
    resolved: dict[str, tuple[float, int | None]] = {}
    for e in events(db, RESOLUTION):
        p = e["payload"]
        payout = resolution_payout(p)
        if e["market_id"] is not None and payout is not None:
            closed = p.get("closed_ts")
            resolved.setdefault(
                e["market_id"],
                (
                    payout,
                    int(closed) if isinstance(closed, (int, float)) else e["timestamp"],
                ),
            )
    snaps = _Snapshots(snapshots_root or books_dir())
    out: list[Decision] = []
    excluded: dict[str, int] = {}

    def skip(reason: str) -> None:
        excluded[reason] = excluded.get(reason, 0) + 1

    for e in events(db, DECISION, since=since):
        p = e["payload"]
        market = p.get("market") or {}
        if category and (market.get("category") or "").lower() != category.lower():
            continue
        mid = str(market.get("id") or e["market_id"] or "")
        at = int(p.get("decision_at") or e["timestamp"])
        outcome, closed_at = resolved.get(mid, (None, None))
        reason = _exclusion(p, closed_at, at)
        if reason:
            skip(reason)
            continue
        snap = (
            snaps.get(p["snapshot_id"])
            if isinstance(p.get("snapshot_id"), str)
            else None
        )
        books = (snap or {}).get("books") or {}
        yes, no = (books.get(s) or {} for s in ("yes", "no"))
        yes_asks, no_asks = _levels(yes.get("asks")), _levels(no.get("asks"))
        if yes_asks is None and no_asks is None:
            skip("no recorded order book")
            continue
        k = p.get("kelly") or {}
        cfg = p.get("config") or {}
        mult = k.get("multiplier")
        haircut = k.get("liquidity_haircut")
        out.append(
            Decision(
                event_id=e["id"],
                at=at,
                market_id=mid,
                slug=market.get("slug"),
                category=market.get("category"),
                q=float(p["model_prob"]),
                p_low=p.get("p_low"),
                p_high=p.get("p_high"),
                multiplier=(
                    float(mult)
                    if isinstance(mult, (int, float))
                    else _setting(cfg, "risk.kelly_multiplier")
                ),
                haircut=float(haircut) if isinstance(haircut, (int, float)) else 1.0,
                max_position_pct=_setting(cfg, "risk.max_position_pct"),
                min_edge=_setting(cfg, "risk.min_edge_threshold"),
                yes_asks=yes_asks,
                no_asks=no_asks,
                hidden_depth={
                    s: int(((b.get("levels_available") or {}).get("asks")) or 0)
                    > len(b.get("asks") or [])
                    for s, b in (("yes", yes), ("no", no))
                },
                payout_yes=outcome,
                closed_at=closed_at,
                source=str(p.get("source") or "cli"),
                fee=_fee(market.get("fee_schedule")),
                max_order_shares=_number(cfg.get("mandate.max_shares_per_order")),
                max_order_notional=_number(cfg.get("mandate.max_notional_per_order")),
                min_order_size=_number((p.get("quote") or {}).get("min_order_size")),
            )
        )
    return out, excluded


def _size(policy: str, d: Decision, cash: float, start: float) -> KellyResult | None:
    """The bet a policy places on one decision, or None for no bet."""
    rng = (d.p_low, d.p_high) if d.p_low is not None and d.p_high is not None else None
    fee = d.fee or NO_FEES

    def kelly(
        q: float,
        mult: float,
        yes: list[BookLevel] | None,
        no: list[BookLevel] | None,
        **limits: Any,
    ) -> KellyResult:
        return kelly_on_books(
            model_prob=q,
            yes_asks=yes,
            no_asks=no,
            bankroll=cash,
            multiplier=mult,
            max_position_pct=d.max_position_pct,
            min_edge=d.min_edge,
            fee=fee,
            liquidity_haircut=d.haircut,
            prob_range=rng,
            **limits,
        )

    fixed = {"full": 1.0, "half": 0.5, "quarter": 0.25}
    if policy in fixed:
        k = kelly(d.q, fixed[policy], d.yes_asks, d.no_asks)
    elif policy == "pmbot":
        k = kelly(
            d.q,
            d.multiplier,
            d.yes_asks,
            d.no_asks,
            max_order_shares=d.max_order_shares,
            max_order_notional=d.max_order_notional,
            min_order_size=d.min_order_size,
        )
    elif policy == "range-low":
        if rng is None:
            return None
        side = kelly(d.q, d.multiplier, d.yes_asks, d.no_asks).side
        # Same side as the point estimate, sized at the end of the range least
        # favourable to it: low for YES, high for NO (so 1 − high wins).
        k = (
            kelly(rng[0], d.multiplier, d.yes_asks, None)
            if side == "yes"
            else kelly(rng[1], d.multiplier, None, d.no_asks)
        )
        if k.side != side:
            return None
    elif policy == "flat-2%":
        # Same side as the point estimate; skip when the best ask leaves less
        # than the minimum edge. Never pays above win − min_edge, like Kelly.
        k = kelly(d.q, d.multiplier, d.yes_asks, d.no_asks)
        asks = (d.yes_asks if k.side == "yes" else d.no_asks) or []
        win = d.q if k.side == "yes" else 1 - d.q
        asks = [
            lv
            for lv in asks
            if win - lv.price - fee_per_share(fee, lv.price) >= d.min_edge - 1e-9
        ]
        if not asks:
            return None
        stake = min(FLAT_STAKE_PCT * start, cash)
        est = walk_buy(asks, math.inf, max_cost=stake)
        shares = math.floor(est.fillable_shares * 100 + 1e-6) / 100
        if shares <= 0 or est.gross_vwap is None:
            return None
        k = replace(
            k,
            shares=shares,
            dollars=round(
                shares * est.gross_vwap
                + (fill_fee(fee, [(s, p, "taker") for s, p in est.matches]).fee or 0.0),
                2,
            ),
            entry_price=est.gross_vwap,
            # Short of the stake: the recorded levels (or the price bound) ran out.
            depth_limited=est.gross_cost < stake - 0.01,
        )
    else:
        raise ValueError(policy)
    if k.shares <= 0 or k.entry_price is None:
        return None
    return k


def simulate(
    decisions: list[Decision],
    *,
    start: float,
    policies: tuple[Policy, ...] = POLICIES,
) -> list[PolicyResult]:
    """Replay every policy over the same decisions, each with its own bankroll."""
    timeline: list[tuple[int, int, Callable[[PolicyResult], None]]] = []
    results = [PolicyResult(policy=p, start=start, cash=start) for p in policies]

    def open_(d: Decision) -> Callable[[PolicyResult], None]:
        def run(r: PolicyResult) -> None:
            if any(b.market_id == d.market_id and b.won is None for b in r.bets):
                return  # one position per market
            k = _size(r.policy.name, d, r.cash, start)
            if k is None:
                r.skipped += 1
                return
            cost = min(k.dollars, r.cash)
            r.cash -= cost
            r.bets.append(
                Bet(
                    policy=r.policy.name,
                    decision_event_id=d.event_id,
                    market_id=d.market_id,
                    slug=d.slug,
                    opened_at=d.at,
                    side=k.side,
                    shares=k.shares,
                    cost=cost,
                    vwap=k.entry_price or 0.0,
                    bankroll_at_entry=cost + r.cash,
                    source=d.source,
                    depth_truncated=bool(
                        k.depth_limited and d.hidden_depth.get(k.side)
                    ),
                )
            )

        return run

    def close(d: Decision) -> Callable[[PolicyResult], None]:
        def run(r: PolicyResult) -> None:
            for b in r.bets:
                if (
                    b.market_id == d.market_id
                    and b.closed_at is None
                    and b.payout_yes is None
                ):
                    b.payout_yes, b.closed_at = d.payout_yes, d.closed_at
                    r.cash += b.shares * (b.payout_held or 0.0)

        return run

    closing: dict[str, Decision] = {}
    for d in decisions:
        timeline.append((d.at, 1, open_(d)))
        if d.payout_yes is not None and d.market_id not in closing:
            closing[d.market_id] = d
    for d in closing.values():
        # Order: at equal times, a close (0) runs before an open (1).
        timeline.append((d.closed_at if d.closed_at is not None else d.at, 0, close(d)))
    timeline.sort(key=lambda t: (t[0], t[1]))
    for r in results:
        peak = r.equity
        for _, _, step in timeline:
            step(r)
            peak = max(peak, r.equity)
            if peak > 0:
                r.max_drawdown = max(r.max_drawdown, 1 - r.equity / peak)
    return results


def run_kelly_backtest(
    db: sqlite3.Connection,
    *,
    since: int | None = None,
    category: str | None = None,
    start: float | None = None,
    snapshots_root: Path | None = None,
) -> KellyBacktest:
    bankroll = start if start is not None else num_setting("paper.bankroll")
    decisions, excluded = load_decisions(
        db, since=since, category=category, snapshots_root=snapshots_root
    )
    results = simulate(decisions, start=bankroll)
    resolved_markets = len({d.market_id for d in decisions if d.payout_yes is not None})
    bt = KellyBacktest(
        start_bankroll=bankroll,
        decisions=len(decisions),
        resolved_markets=resolved_markets,
        markets=len({d.market_id for d in decisions}),
        excluded=excluded,
        results=results,
        by_source=[
            SourceBreakdown(
                source,
                len(own),
                len({d.market_id for d in own}),
                simulate(own, start=bankroll, policies=POLICIES[:1])[0],
            )
            for source in sorted({d.source for d in decisions})
            for own in [[d for d in decisions if d.source == source]]
        ],
    )
    gross = sum(1 for d in decisions if d.fee is None)
    if gross:
        bt.warnings.append(
            f"{gross} decision(s) recorded no fee schedule: replayed gross of fees."
        )
    n = max((len(r.resolved) for r in results), default=0)
    if n < MIN_SAMPLE:
        bt.warnings.append(
            f"Only {n} resolved bet(s) per policy (fewer than {MIN_SAMPLE}): the differences between policies are noise, not evidence."
        )
    unresolved = len({d.market_id for d in decisions if d.payout_yes is None})
    if unresolved:
        bt.warnings.append(
            f"{unresolved} market(s) not resolved yet: their positions are held at cost, so final equity is not marked to market. Run `pmbot settle` after they resolve."
        )
    if any(r.depth_truncated for r in results):
        bt.warnings.append(
            "Some bets used every recorded level while the live book had more: they may be undersized. Raise `history.book_levels` to record more depth."
        )
    return bt
