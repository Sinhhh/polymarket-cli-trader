"""Execution quality: how orders filled against what the book said when they
were placed. Metrics only: nothing here changes a trading decision.

Every order since schema v5 stores a pre-trade estimate (`orders.pretrade`,
built by `trading.execution.pretrade_estimate` from the same book the order's
caps were checked on). Each order's fills are measured against it:

- vs mid      — fill VWAP against the mid when the order was placed: the full
                cost of crossing the spread and walking the book;
- vs touch    — against the best ask (buy) or best bid (sell): the cost of
                depth beyond the first level, and of the book moving;
- vs estimate — against the VWAP the book promised for the immediate fill:
                how far the real fill strayed from the walk;
- vs bound    — against the limit, or touch ± slippage: never above 0, since
                no fill crosses its bound. More negative = more room left.

All four are costs in dollars per share, signed so that positive is worse for
pmbot (paid more on a buy, received less on a sell). Averages weigh by shares.

Fills booked at the order's limit because no trade record was found
(`price_source` 'order_limit') have no real price: they count toward the
filled shares and the fill rate, never toward a price metric. Orders from
before v5 have no estimate: only `vs bound` and the fill rate apply to them.
Paper vs live (`paper_vs_live`): for each live order with an estimate, the
estimate is what a paper order would have got on the same book. It is compared
with the order's immediate fills — those booked within IMMEDIATE_SECONDS of the
order, i.e. the post response and the read-back `execute_order` does right
after submitting — on shares, VWAP and fee per share. Fills `sync` books later
are the part a paper order (which never rests) would not have had; their time
is when `sync` booked them, an upper bound on when they matched. Both fees are
estimates (`trading/fees.py`) until the exchange reports actual fees: the fee
gap shows the role (maker/taker) and price differences, not an exchange bill.
No paper trade is created.

Paper fills are the estimate by construction, so paper `vs estimate` is 0
(up to the 4-decimal rounding of the booked price);
the paper figures show what the book costs, not how well an exchange filled.
How far the book moves right after them is what `fill_checks` adds: the runtime's
own second look at the book (autonomy/fill_check.py).
"""

from __future__ import annotations

import json
import sqlite3
from collections import defaultdict
from dataclasses import asdict, dataclass, field
from statistics import median
from typing import Any

from ..db import now_sec
from ..history.store import FILL_CHECK, events

ASSUMED_PRICE_SOURCES = {"order_limit"}
# Fills booked this soon after the order count as its immediate execution: the
# post response and the read-back right after it.
IMMEDIATE_SECONDS = 30
# Shares within this (or 1% of the estimate) count as "as estimated".
SHARE_TOLERANCE = 0.01
UNRESOLVED_STATUSES = {"submitting", "unknown"}
FINAL_STATUSES = {"filled", "cancelled", "expired"}
METRICS = ("vs_mid", "vs_touch", "vs_estimate", "vs_bound")


@dataclass
class OrderExecution:
    order_ref: int
    mode: str
    source: str
    action: str
    side: str
    market: str
    status: str
    created_at: int
    requested_shares: float
    filled_shares: float
    priced_shares: float  # filled at a real price (not assumed at the limit)
    fill_vwap: float | None
    fees: float  # known fees only
    fees_unknown: int  # fills whose fee is unknown
    has_estimate: bool
    est_shares: float | None
    est_vwap: float | None
    mid: float | None
    touch: float | None
    bound: float
    vs_mid: float | None
    vs_touch: float | None
    vs_estimate: float | None
    vs_bound: float | None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class ExecutionGroup:
    mode: str
    source: str
    orders: int = 0  # orders with at least one fill
    final_orders: int = 0  # filled / cancelled / expired: the fill rate's base
    requested_final: float = 0.0
    filled_final: float = 0.0
    filled_shares: float = 0.0
    priced_shares: float = 0.0
    assumed_shares: float = 0.0
    no_estimate: int = 0
    fees: float = 0.0
    fees_unknown: int = 0
    # Share-weighted mean cost per metric, and the shares it covers.
    means: dict[str, float | None] = field(default_factory=dict)
    covered: dict[str, float] = field(default_factory=dict)
    cost_vs_mid: float | None = None  # dollars: Σ shares × vs_mid

    @property
    def fill_rate(self) -> float | None:
        return (
            self.filled_final / self.requested_final if self.requested_final else None
        )

    def to_dict(self) -> dict[str, Any]:
        return {**asdict(self), "fill_rate": self.fill_rate}


@dataclass
class LiveComparison:
    """One live order: the paper estimate on its book vs what it really got."""

    order_ref: int
    source: str
    action: str
    market: str
    created_at: int
    requested_shares: float
    est_shares: float
    est_vwap: float | None
    est_fee_per_share: float | None
    imm_shares: float  # booked within IMMEDIATE_SECONDS
    imm_priced_shares: float
    imm_vwap: float | None
    imm_fee_per_share: float | None
    later_shares: float  # booked by a later `sync`
    later_booked_after: int | None  # seconds from the order to the last later fill
    share_gap: float  # imm − est: < 0 the book promised more than the order got
    outcome: str  # 'as_estimated' | 'less' | 'more'
    price_gap: float | None  # cost-signed imm VWAP − est VWAP (+ = worse)
    fee_gap: float | None  # imm − est fee per share (+ = paid more)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class LiveComparisonGroup:
    source: str
    orders: int = 0
    no_estimate: int = 0  # live orders from before the estimate was recorded
    unresolved: int = 0  # outcome unknown: run `pmbot sync`
    est_shares: float = 0.0
    imm_shares: float = 0.0
    later_shares: float = 0.0
    as_estimated: int = 0
    less: int = 0
    more: int = 0
    price_gap: float | None = None  # share-weighted
    price_gap_shares: float = 0.0
    fee_gap: float | None = None  # share-weighted
    fee_gap_shares: float = 0.0

    @property
    def immediate_ratio(self) -> float | None:
        return self.imm_shares / self.est_shares if self.est_shares else None

    def to_dict(self) -> dict[str, Any]:
        return {**asdict(self), "immediate_ratio": self.immediate_ratio}


@dataclass
class FillChecks:
    """The runtime's paper fills against the same book a little later."""

    fills: int
    failed: int = 0  # the book could not be read again: in no other figure
    filled_shares: float = 0.0
    still_fillable: float = 0.0  # within the order's bound
    price_gap: float | None = None  # cost-signed, over the still fillable shares
    median_seconds: float | None = None

    @property
    def still_fillable_share(self) -> float | None:
        return self.still_fillable / self.filled_shares if self.filled_shares else None

    def to_dict(self) -> dict[str, Any]:
        return {**asdict(self), "still_fillable_share": self.still_fillable_share}


def fill_checks(db: sqlite3.Connection, since: int) -> FillChecks | None:
    found = [e["payload"] for e in events(db, FILL_CHECK, since=since)]
    if not found:
        return None
    read = [p for p in found if p["error"] is None]
    out = FillChecks(len(found), len(found) - len(read))
    if not read:
        return out
    out.filled_shares = round(sum(p["filled_shares"] for p in read), 6)
    out.still_fillable = round(sum(p["still_fillable"] for p in read), 6)
    out.median_seconds = round(median(p["seconds"] for p in read), 1)
    if out.still_fillable > 0:
        cost = sum(
            p["still_fillable"] * (_cost(p["action"], p["vwap"], p["fill_price"]) or 0)
            for p in read
        )
        out.price_gap = round(cost / out.still_fillable, 6)
    return out


@dataclass
class ExecutionReport:
    since: int
    days: float
    mode: str | None  # None: both, reported apart
    groups: list[ExecutionGroup]
    orders: list[OrderExecution]
    # Live orders only: the paper estimate vs the real execution.
    paper_vs_live: list[LiveComparisonGroup] = field(default_factory=list)
    live_comparisons: list[LiveComparison] = field(default_factory=list)
    fill_checks: FillChecks | None = None  # paper fills of the runtime only

    def to_dict(self) -> dict[str, Any]:
        return {
            "since": self.since,
            "days": self.days,
            "mode": self.mode,
            "groups": [g.to_dict() for g in self.groups],
            "orders": [o.to_dict() for o in self.orders],
            "paper_vs_live": [g.to_dict() for g in self.paper_vs_live],
            "live_comparisons": [c.to_dict() for c in self.live_comparisons],
            "fill_checks": self.fill_checks.to_dict() if self.fill_checks else None,
        }


def _cost(action: str, fill: float | None, ref: float | None) -> float | None:
    if fill is None or ref is None:
        return None
    sign = 1.0 if action == "buy" else -1.0
    return round(sign * (fill - ref), 6)


def order_execution(
    order: dict[str, Any], fills: list[dict[str, Any]]
) -> OrderExecution:
    """The execution metrics of one order from its row and its fills."""
    priced = [f for f in fills if f["price_source"] not in ASSUMED_PRICE_SOURCES]
    priced_shares = sum(f["shares"] for f in priced)
    vwap = (
        round(sum(f["shares"] * f["price"] for f in priced) / priced_shares, 6)
        if priced_shares > 0
        else None
    )
    est: dict[str, Any] = json.loads(order["pretrade"]) if order.get("pretrade") else {}
    action = order["action"]
    bound = est.get("bound", order["bound"])
    return OrderExecution(
        order_ref=order["id"],
        mode=order["mode"],
        source=order["source"],
        action=action,
        side=order["side"],
        market=order.get("slug") or order.get("question") or order["market_id"],
        status=order["status"],
        created_at=order["created_at"],
        requested_shares=order["requested_shares"],
        filled_shares=round(sum(f["shares"] for f in fills), 6),
        priced_shares=round(priced_shares, 6),
        fill_vwap=vwap,
        fees=round(sum(f["fee"] for f in fills if f["fee"] is not None), 6),
        fees_unknown=sum(1 for f in fills if f["fee"] is None),
        has_estimate=bool(est),
        est_shares=est.get("est_shares"),
        est_vwap=est.get("est_vwap"),
        mid=est.get("mid"),
        touch=est.get("touch"),
        bound=bound,
        vs_mid=_cost(action, vwap, est.get("mid")),
        vs_touch=_cost(action, vwap, est.get("touch")),
        vs_estimate=_cost(action, vwap, est.get("est_vwap")),
        vs_bound=_cost(action, vwap, bound),
    )


def execution_report(
    db: sqlite3.Connection, *, paper: bool | None = None, days: float = 30
) -> ExecutionReport:
    since = now_sec() - int(days * 86400)
    where = "created_at >= ?"
    args: list[Any] = [since]
    if paper is not None:
        where += " AND mode = ?"
        args.append("paper" if paper else "live")
    orders = [
        dict(r)
        for r in db.execute(
            f"SELECT * FROM orders WHERE {where} ORDER BY created_at, id", args
        ).fetchall()
    ]
    fills: dict[int, list[dict[str, Any]]] = defaultdict(list)
    if orders:
        refs = [o["id"] for o in orders]
        for r in db.execute(
            "SELECT order_ref, shares, price, fee, price_source, timestamp FROM fills "
            f"WHERE order_ref IN ({', '.join('?' for _ in refs)}) ORDER BY id",
            refs,
        ).fetchall():
            fills[r["order_ref"]].append(dict(r))

    groups: dict[tuple[str, str], ExecutionGroup] = {}
    sums: dict[tuple[str, str], dict[str, float]] = defaultdict(
        lambda: defaultdict(float)
    )
    rows: list[OrderExecution] = []
    for o in orders:
        key = (o["mode"], o["source"])
        g = groups.setdefault(key, ExecutionGroup(mode=o["mode"], source=o["source"]))
        f = fills.get(o["id"], [])
        if o["status"] in FINAL_STATUSES:
            g.final_orders += 1
            g.requested_final += o["requested_shares"]
            g.filled_final += sum(x["shares"] for x in f)
        if not f:
            continue
        e = order_execution(o, f)
        rows.append(e)
        g.orders += 1
        g.filled_shares += e.filled_shares
        g.priced_shares += e.priced_shares
        g.assumed_shares += e.filled_shares - e.priced_shares
        g.no_estimate += 0 if e.has_estimate else 1
        g.fees += e.fees
        g.fees_unknown += e.fees_unknown
        s = sums[key]
        for m in METRICS:
            v = getattr(e, m)
            if v is not None and e.priced_shares > 0:
                s[m] += v * e.priced_shares
                s[m + "_n"] += e.priced_shares

    for key, g in groups.items():
        s = sums[key]
        for m in METRICS:
            n = s.get(m + "_n", 0.0)
            g.covered[m] = round(n, 6)
            g.means[m] = round(s[m] / n, 6) if n > 0 else None
        if g.covered["vs_mid"] > 0:
            g.cost_vs_mid = round(s["vs_mid"], 4)
        for attr in ("filled_shares", "priced_shares", "assumed_shares", "fees"):
            setattr(g, attr, round(getattr(g, attr), 6))
    ordered = sorted(groups.values(), key=lambda g: (g.mode != "live", g.source))
    comparisons, compared = paper_vs_live(
        [o for o in orders if o["mode"] == "live"], fills
    )
    return ExecutionReport(
        since=since,
        days=days,
        mode=None if paper is None else ("paper" if paper else "live"),
        groups=[g for g in ordered if g.orders or g.final_orders],
        orders=rows,
        paper_vs_live=compared,
        live_comparisons=comparisons,
        fill_checks=None if paper is False else fill_checks(db, since),
    )


def _vwap(fills: list[dict[str, Any]]) -> tuple[float, float | None]:
    priced = [f for f in fills if f["price_source"] not in ASSUMED_PRICE_SOURCES]
    n = sum(f["shares"] for f in priced)
    return n, (sum(f["shares"] * f["price"] for f in priced) / n if n > 0 else None)


def _per_share(fills: list[dict[str, Any]], shares: float) -> float | None:
    if shares <= 0 or any(f["fee"] is None for f in fills):
        return None
    return sum(f["fee"] for f in fills) / shares


def compare_live_order(
    order: dict[str, Any], fills: list[dict[str, Any]]
) -> LiveComparison | None:
    """The paper estimate of one live order against its real execution, or None
    when the order has no estimate."""
    if not order.get("pretrade"):
        return None
    est = json.loads(order["pretrade"])
    cutoff = order["created_at"] + IMMEDIATE_SECONDS
    imm = [f for f in fills if f["timestamp"] <= cutoff]
    later = [f for f in fills if f["timestamp"] > cutoff]
    imm_shares = sum(f["shares"] for f in imm)
    priced, vwap = _vwap(imm)
    est_shares = est.get("est_shares") or 0.0
    est_fee = est.get("est_fee")
    gap = imm_shares - est_shares
    tol = max(SHARE_TOLERANCE, 0.01 * est_shares)
    imm_fps = _per_share(imm, imm_shares)
    est_fps = est_fee / est_shares if est_fee is not None and est_shares > 0 else None
    return LiveComparison(
        order_ref=order["id"],
        source=order["source"],
        action=order["action"],
        market=order.get("slug") or order.get("question") or order["market_id"],
        created_at=order["created_at"],
        requested_shares=order["requested_shares"],
        est_shares=est_shares,
        est_vwap=est.get("est_vwap"),
        est_fee_per_share=round(est_fps, 6) if est_fps is not None else None,
        imm_shares=round(imm_shares, 6),
        imm_priced_shares=round(priced, 6),
        imm_vwap=round(vwap, 6) if vwap is not None else None,
        imm_fee_per_share=round(imm_fps, 6) if imm_fps is not None else None,
        later_shares=round(sum(f["shares"] for f in later), 6),
        later_booked_after=(
            max(f["timestamp"] for f in later) - order["created_at"] if later else None
        ),
        share_gap=round(gap, 6),
        outcome="as_estimated" if abs(gap) <= tol else ("less" if gap < 0 else "more"),
        price_gap=_cost(order["action"], vwap, est.get("est_vwap")),
        fee_gap=(
            round(imm_fps - est_fps, 6)
            if imm_fps is not None and est_fps is not None
            else None
        ),
    )


def paper_vs_live(
    live_orders: list[dict[str, Any]], fills: dict[int, list[dict[str, Any]]]
) -> tuple[list[LiveComparison], list[LiveComparisonGroup]]:
    groups: dict[str, LiveComparisonGroup] = {}
    rows: list[LiveComparison] = []
    for o in live_orders:
        if o["status"] == "rejected":
            continue  # never on the exchange: nothing to compare
        g = groups.setdefault(o["source"], LiveComparisonGroup(source=o["source"]))
        if o["status"] in UNRESOLVED_STATUSES:
            g.unresolved += 1
            continue
        cmp = compare_live_order(o, fills.get(o["id"], []))
        if cmp is None:
            g.no_estimate += 1
            continue
        rows.append(cmp)
        g.orders += 1
        g.est_shares += cmp.est_shares
        g.imm_shares += cmp.imm_shares
        g.later_shares += cmp.later_shares
        setattr(g, cmp.outcome, getattr(g, cmp.outcome) + 1)
        if cmp.price_gap is not None and cmp.imm_priced_shares > 0:
            w = cmp.imm_priced_shares
            g.price_gap = (g.price_gap or 0.0) + cmp.price_gap * w
            g.price_gap_shares += w
        if cmp.fee_gap is not None and cmp.imm_shares > 0:
            g.fee_gap = (g.fee_gap or 0.0) + cmp.fee_gap * cmp.imm_shares
            g.fee_gap_shares += cmp.imm_shares
    for g in groups.values():
        if g.price_gap is not None:
            g.price_gap = round(g.price_gap / g.price_gap_shares, 6)
        if g.fee_gap is not None:
            g.fee_gap = round(g.fee_gap / g.fee_gap_shares, 6)
        for attr in (
            "est_shares",
            "imm_shares",
            "later_shares",
            "price_gap_shares",
            "fee_gap_shares",
        ):
            setattr(g, attr, round(getattr(g, attr), 6))
    return rows, sorted(groups.values(), key=lambda g: g.source)
