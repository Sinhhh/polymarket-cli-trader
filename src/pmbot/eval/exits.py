"""Exit backtest (`pmbot backtest --mode exits`): would selling on an exit rule
have beaten holding to resolution, judged on the review observations recorded
while each position was open?

Inputs, all point in time:
- REVIEW_OBSERVATION events from `review --record` (paper or live ledger) and
  `review --shadow --record` (the shadow portfolio). Each holds the shares and
  entry price, the model's value for the side held and its range, the hold edge,
  the action review chose, and the bids then: how many shares they absorb and
  at what VWAP, gross and (since 0.11.2) net of the taker fee;
- RESOLUTION events: the verified outcome and the actual close time.

The unit is a position: one (source, position id). Paper, live and shadow
positions are evaluated apart, never pooled, since the same market can appear
in more than one. A position is evaluated when its market resolved and it has
at least one usable observation (point-in-time data, made before the close).

Each rule walks a position's observations in time order and sells at the first
one that triggers: the liquidatable shares at the recorded net VWAP; any shares the
bids could not absorb are held to resolution. Rules that read the hold edge
skip observations without one (no report, stale report, no bids, market
unavailable). The position replayed is the one first observed: later manual
buys or sells in the ledger are not followed.

Reviews recorded before 0.11.2 have no net price: they are replayed gross of
fees, and counted. A review whose exit fee was unknown never sells. The recorded VWAP walks the whole visible bid side, while the
`sell` review suggests caps slippage at 2¢, so a real exit may sell fewer
shares. Observations come only as often as review ran, so an exit is late by up
to one review interval. Small samples prove nothing: see MIN_SAMPLE."""

from __future__ import annotations

import sqlite3
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from ..db.schema import resolution_payout
from ..history.store import RESOLUTION, REVIEW_OBSERVATION, events
from .clusters import MIN_EVENTS, bootstrap_interval, cluster_key, market_events

MIN_SAMPLE = MIN_EVENTS  # resolved events per source below which nothing is concluded
SOURCES = ("shadow", "paper", "live")


@dataclass
class Observation:
    event_id: int
    at: int
    action: str | None
    hold_edge: float | None
    hold_edge_low: float | None
    # What a share sold for: net of the fee; gross for reviews from before net
    # prices were recorded; None when the fee was unknown.
    sell_price: float | None
    liquidatable_shares: float
    timing: str | None
    gross_only: bool = False


@dataclass(frozen=True)
class Rule:
    name: str
    description: str
    triggers: Callable[[Observation], bool]


def _edge_below(x: float) -> Callable[[Observation], bool]:
    return lambda o: o.hold_edge is not None and o.hold_edge < x - 1e-9


RULES = (
    Rule("hold", "hold every position to resolution", lambda o: False),
    Rule(
        "pmbot", "sell at the first EXIT review recorded", lambda o: o.action == "EXIT"
    ),
    Rule(
        "pmbot+reassess",
        "sell at the first EXIT or REASSESS",
        lambda o: o.action in ("EXIT", "REASSESS"),
    ),
    Rule("edge<0", "sell once the hold edge is negative", _edge_below(0.0)),
    Rule("edge<-5pp", "sell once the hold edge is below −5pp", _edge_below(-0.05)),
    Rule(
        "range-low<0",
        "sell once the hold edge is negative at the unfavourable end of the range",
        lambda o: o.hold_edge_low is not None and o.hold_edge_low < -1e-9,
    ),
)


@dataclass
class Position:
    source: str
    position_id: int
    market_id: str
    slug: str | None
    side: str
    shares: float
    entry: float
    observations: list[Observation]
    payout_yes: float | None
    closed_at: int | None
    event_id: str | None = None

    @property
    def cluster(self) -> str:
        return cluster_key(self.market_id, self.event_id)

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
    def cost(self) -> float:
        return self.shares * self.entry

    @property
    def hold_pnl(self) -> float | None:
        if self.payout_held is None:
            return None
        return self.shares * (self.payout_held - self.entry)


@dataclass
class Outcome:
    rule: str
    position: Position
    exit_at: int | None = None
    exit_event_id: int | None = None
    exit_price: float | None = None
    exit_shares: float = 0.0
    pnl: float = 0.0

    @property
    def vs_hold(self) -> float:
        return self.pnl - (self.position.hold_pnl or 0.0)


def replay(rule: Rule, p: Position) -> Outcome:
    """Sell at the first observation that triggers the rule, if any."""
    payout = p.payout_held
    assert payout is not None
    for o in p.observations:
        if o.sell_price is None or o.liquidatable_shares <= 0 or not rule.triggers(o):
            continue
        sold = min(o.liquidatable_shares, p.shares)
        kept = p.shares - sold
        pnl = sold * o.sell_price + kept * payout - p.cost
        return Outcome(rule.name, p, o.at, o.event_id, o.sell_price, sold, pnl)
    return Outcome(rule.name, p, pnl=p.hold_pnl or 0.0)


@dataclass
class RuleResult:
    rule: Rule
    outcomes: list[Outcome]
    # 95% interval of the total vs hold, resampling events.
    ci: tuple[float, float] | None = None

    @property
    def exits(self) -> int:
        return sum(1 for o in self.outcomes if o.exit_at is not None)

    @property
    def pnl(self) -> float:
        return sum(o.pnl for o in self.outcomes)

    @property
    def vs_hold(self) -> float:
        return sum(o.vs_hold for o in self.outcomes)

    @property
    def helped(self) -> int:
        return sum(1 for o in self.outcomes if o.vs_hold > 1e-9)

    @property
    def hurt(self) -> int:
        return sum(1 for o in self.outcomes if o.vs_hold < -1e-9)

    @property
    def roi(self) -> float | None:
        cost = sum(o.position.cost for o in self.outcomes)
        return self.pnl / cost if cost > 0 else None


@dataclass
class SourceResult:
    source: str
    positions: int  # resolved and evaluated
    events: int  # the independent observations among them
    open_positions: int
    observations: int
    results: list[RuleResult]


@dataclass
class ExitBacktest:
    sources: list[SourceResult]
    excluded: dict[str, int]
    warnings: list[str] = field(default_factory=list)


def _num(v: Any) -> float | None:
    return float(v) if isinstance(v, (int, float)) and not isinstance(v, bool) else None


def load_positions(
    db: sqlite3.Connection, *, since: int | None = None
) -> tuple[list[Position], dict[str, int]]:
    """Positions with their usable observations, and observations left out, by reason."""
    resolved: dict[str, tuple[float, int]] = {}
    for e in events(db, RESOLUTION):
        p = e["payload"]
        payout = resolution_payout(p)
        if e["market_id"] is not None and payout is not None:
            closed = _num(p.get("closed_ts"))
            resolved.setdefault(
                e["market_id"],
                (payout, int(closed) if closed is not None else e["timestamp"]),
            )
    excluded: dict[str, int] = {}
    event_of = market_events(db)

    def skip(reason: str) -> None:
        excluded[reason] = excluded.get(reason, 0) + 1

    by_key: dict[tuple[str, int], Position] = {}
    for e in events(db, REVIEW_OBSERVATION, since=since):
        p = e["payload"]
        source, pid = p.get("mode"), p.get("position_id")
        shares, entry = _num(p.get("shares")), _num(p.get("avg_price"))
        if source not in SOURCES or not isinstance(pid, int) or not p.get("market_id"):
            skip("not linked to a position")
            continue
        if (
            shares is None
            or shares <= 0
            or entry is None
            or p.get("side") not in ("yes", "no")
        ):
            skip("no shares or entry price")
            continue
        if not p.get("pit_ok", True):
            skip("data after the observation")
            continue
        market = str(p["market_id"])
        outcome, closed_at = resolved.get(market, (None, None))
        at = int(_num(p.get("observed_at")) or e["timestamp"])
        if closed_at is not None and at >= closed_at:
            skip("made after the market closed")
            continue
        key = (source, pid)
        pos = by_key.get(key)
        if pos is None:
            pos = by_key[key] = Position(
                source=source,
                position_id=pid,
                market_id=market,
                slug=p.get("slug"),
                side=p["side"],
                shares=shares,
                entry=entry,
                observations=[],
                payout_yes=outcome,
                closed_at=closed_at,
                event_id=event_of.get(market),
            )
        pos.observations.append(
            Observation(
                event_id=e["id"],
                at=at,
                action=p.get("action"),
                hold_edge=_num(p.get("hold_edge")),
                hold_edge_low=_num(p.get("hold_edge_low")),
                sell_price=_num(p.get("net_vwap" if "net_vwap" in p else "gross_vwap")),
                liquidatable_shares=_num(p.get("liquidatable_shares")) or 0.0,
                timing=p.get("timing"),
                gross_only="net_vwap" not in p,
            )
        )
    for pos in by_key.values():
        pos.observations.sort(key=lambda o: (o.at, o.event_id))
    return list(by_key.values()), excluded


def run_exit_backtest(
    db: sqlite3.Connection, *, since: int | None = None, rules: tuple[Rule, ...] = RULES
) -> ExitBacktest:
    positions, excluded = load_positions(db, since=since)
    bt = ExitBacktest(sources=[], excluded=excluded)
    for source in SOURCES:
        mine = [p for p in positions if p.source == source]
        if not mine:
            continue
        done = [p for p in mine if p.won is not None]
        n_events = len({p.cluster for p in done})
        results = []
        for rule in rules:
            outs = [replay(rule, p) for p in done]
            rr = RuleResult(rule, outs)
            if rule.name != "hold":
                rr.ci = bootstrap_interval(
                    ((o.position.cluster, o.vs_hold, 1.0) for o in outs), total=True
                )
            results.append(rr)
        bt.sources.append(
            SourceResult(
                source=source,
                positions=len(done),
                events=n_events,
                open_positions=len(mine) - len(done),
                observations=sum(len(p.observations) for p in done),
                results=results,
            )
        )
        gross = sum(o.gross_only for p in done for o in p.observations)
        if gross:
            bt.warnings.append(
                f"{source}: {gross} observation(s) from before 0.11.2 are replayed gross of fees."
            )
        if n_events < MIN_SAMPLE:
            bt.warnings.append(
                f"{source}: only {n_events} resolved event(s) in {len(done)} position(s) (fewer than {MIN_SAMPLE} events): "
                "the differences between rules are noise, not evidence."
            )
        if len(mine) > len(done):
            bt.warnings.append(
                f"{source}: {len(mine) - len(done)} position(s) not resolved yet are left out. Run `pmbot settle` after they resolve."
            )
    if any(s.source == "paper" for s in bt.sources) and any(
        s.source == "shadow" for s in bt.sources
    ):
        bt.warnings.append(
            "Paper positions are the signals someone chose to buy; shadow positions are every gate-passing signal. "
            "Read shadow first: paper results also measure that choice."
        )
    return bt
