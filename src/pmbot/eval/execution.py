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
Paper fills are the estimate by construction, so paper `vs estimate` is 0
(up to the 4-decimal rounding of the booked price);
the paper figures show what the book costs, not how well an exchange filled.
"""

from __future__ import annotations

import json
import sqlite3
from collections import defaultdict
from dataclasses import asdict, dataclass, field
from typing import Any

from ..db import now_sec

ASSUMED_PRICE_SOURCES = {"order_limit"}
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
class ExecutionReport:
    since: int
    days: float
    mode: str | None  # None: both, reported apart
    groups: list[ExecutionGroup]
    orders: list[OrderExecution]

    def to_dict(self) -> dict[str, Any]:
        return {
            "since": self.since,
            "days": self.days,
            "mode": self.mode,
            "groups": [g.to_dict() for g in self.groups],
            "orders": [o.to_dict() for o in self.orders],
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
            "SELECT order_ref, shares, price, fee, price_source FROM fills "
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
    return ExecutionReport(
        since=since,
        days=days,
        mode=None if paper is None else ("paper" if paper else "live"),
        groups=[g for g in ordered if g.orders or g.final_orders],
        orders=rows,
    )
