"""Events, not markets, are the independent unit of every evaluation (roadmap
v0.11.1 §8.1): the markets of one event resolve together, so counting them apart
makes intervals far too narrow (63% coverage instead of 95%, in simulation).

A market whose event is unknown is a cluster of its own. Below MIN_EVENTS there
is no interval at all: a percentile bootstrap is too narrow there even when it
clusters correctly."""

from __future__ import annotations

import random
import sqlite3
from collections.abc import Iterable

from ..history.store import DECISION, RESOLUTION, events

MIN_EVENTS = 30
BOOTSTRAP_ITERATIONS = 1000
BOOTSTRAP_SEED = 20261219  # fixed, so a report is reproducible


def cluster_key(market_id: str, event_id: str | None) -> str:
    return f"event:{event_id}" if event_id else f"market:{market_id}"


def market_events(db: sqlite3.Connection) -> dict[str, str]:
    """The event of each market, from anything pmbot has recorded about it."""
    out: dict[str, str] = {}
    for table in ("research_reports", "orders"):
        for market, event in db.execute(
            f"SELECT market_id, MIN(event_id) FROM {table} WHERE event_id IS NOT NULL GROUP BY market_id"
        ):
            out.setdefault(str(market), str(event))
    for e in events(db, DECISION):
        m = e["payload"].get("market") or {}
        if e["market_id"] and m.get("event_id"):
            out.setdefault(e["market_id"], str(m["event_id"]))
    for e in events(db, RESOLUTION):
        if e["market_id"] and e["payload"].get("event_id"):
            out.setdefault(e["market_id"], str(e["payload"]["event_id"]))
    return out


def bootstrap_interval(
    rows: Iterable[tuple[str, float, float]],
    *,
    total: bool = False,
    iterations: int = BOOTSTRAP_ITERATIONS,
    seed: int = BOOTSTRAP_SEED,
    level: float = 0.95,
) -> tuple[float, float] | None:
    """Percentile interval (95% by default) of Σa / Σb (of Σa when `total`), resampling whole
    clusters. Each row is (cluster, a, b): b = 1 for a mean. None below
    MIN_EVENTS clusters."""
    sums: dict[str, tuple[float, float]] = {}
    for key, a, b in rows:
        x, y = sums.get(key, (0.0, 0.0))
        sums[key] = (x + a, y + b)
    clusters = [sums[k] for k in sorted(sums)]
    if len(clusters) < MIN_EVENTS:
        return None
    rng = random.Random(seed)
    vals = []
    for _ in range(iterations):
        drawn = rng.choices(clusters, k=len(clusters))
        a = sum(x for x, _ in drawn)
        if total:
            vals.append(a)
        elif b := sum(y for _, y in drawn):
            vals.append(a / b)
    if len(vals) < iterations // 2:
        return None
    vals.sort()
    tail = round((1 - level) / 2, 9)  # 0.025 exactly, not 0.02500000000000002
    return (
        vals[int(tail * len(vals))],
        vals[min(len(vals) - 1, int(round(1 - tail, 9) * len(vals)))],
    )
