"""How long do basket candidates last? Read from the recorded ARB_SCAN events.

A snapshot showing a positive net edge says nothing about whether the edge can
be taken: faster traders usually close it within seconds. Before any simulation
(roadmap v0.7.x), pmbot measures persistence from its own scans.

For each (event, basket) pmbot has observed, an **episode** is a run of
consecutive observations with a positive net profit. For each episode:

- `lasted_at_least`: last positive observation − first. A candidate seen in one
  scan only lasted at least 0 s: it may have lived anywhere between 0 and the
  time to the next scan.
- `gone_within`: next observation without a positive profit − the last positive
  one. None when the episode is still open, or when pmbot did not observe the
  event again (it left the scanned set or stopped being verified).

The precision is the time between scans (`median_interval`): nothing shorter
can be measured. The report never turns an episode into a fill or a P&L.
"""

from __future__ import annotations

import sqlite3
import statistics
import time
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Literal

from ..history.store import ARB_SCAN, events

BasketKey = Literal["yes_all", "no_all"]
EpisodeEnd = Literal["gone", "open", "unobserved"]


@dataclass
class Observation:
    at: float  # epoch seconds of the scan
    profit: float | None
    size: float
    touch_net_edge: float | None


@dataclass
class Episode:
    event_id: str
    slug: str | None
    basket: BasketKey
    first_seen: float
    last_seen: float
    observations: int
    lasted_at_least: float  # seconds
    gone_within: float | None  # seconds after last_seen; None unless end == 'gone'
    end: EpisodeEnd
    max_profit: float
    max_size: float
    first_profit: float


@dataclass
class PersistenceReport:
    days: float
    scans: int
    first_scan: float | None
    last_scan: float | None
    median_interval: float | None  # seconds between scans: the measurement's resolution
    events_observed: int  # structurally verified events seen at least once
    observations: int  # (event, basket) observations
    episodes: list[Episode] = field(default_factory=list)
    seen_once: int = 0  # episodes observed in a single scan
    median_lasted: float | None = None
    warnings: list[str] = field(default_factory=list)


def _ts(scan: dict[str, Any]) -> float:
    iso = scan["payload"].get("scanned_at")
    try:
        return (
            datetime.fromisoformat(iso).timestamp() if iso else float(scan["timestamp"])
        )
    except (TypeError, ValueError):
        return float(scan["timestamp"])


def _profit(q: Any) -> float | None:
    if not isinstance(q, dict):
        return None
    p = q.get("profit")
    return float(p) if isinstance(p, (int, float)) else None


def episodes_from(
    series: list[Observation],
    *,
    event_id: str,
    slug: str | None,
    basket: BasketKey,
    last_scan: float,
    in_last_scan: bool,
) -> list[Episode]:
    """Runs of positive profit in one (event, basket) series, oldest first."""
    out: list[Episode] = []
    run: list[Observation] = []

    def close(end: EpisodeEnd, gone_at: float | None) -> None:
        if not run:
            return
        first, last = run[0], run[-1]
        out.append(
            Episode(
                event_id=event_id,
                slug=slug,
                basket=basket,
                first_seen=first.at,
                last_seen=last.at,
                observations=len(run),
                lasted_at_least=last.at - first.at,
                gone_within=(gone_at - last.at) if gone_at is not None else None,
                end=end,
                max_profit=max(o.profit or 0.0 for o in run),
                max_size=max(o.size for o in run),
                first_profit=first.profit or 0.0,
            )
        )
        run.clear()

    for o in series:
        if o.profit is not None and o.profit > 0:
            run.append(o)
        else:
            close("gone", o.at)
    if run:
        still = in_last_scan and run[-1].at >= last_scan
        close("open" if still else "unobserved", None)
    return out


def persistence_report(
    db: sqlite3.Connection, *, days: float = 7.0
) -> PersistenceReport:
    since = int(time.time() - days * 86400)
    scans = sorted(events(db, ARB_SCAN, since=since), key=_ts)
    times = [_ts(s) for s in scans]
    rep = PersistenceReport(
        days=days,
        scans=len(scans),
        first_scan=times[0] if times else None,
        last_scan=times[-1] if times else None,
        median_interval=(
            statistics.median(b - a for a, b in zip(times, times[1:], strict=False))
            if len(times) > 1
            else None
        ),
        events_observed=0,
        observations=0,
    )
    if not scans:
        rep.warnings.append(
            "No arb-scan recorded in this window: run `pmbot arb-scan --interval 60`."
        )
        return rep

    series: dict[tuple[str, BasketKey], list[Observation]] = {}
    slugs: dict[str, str | None] = {}
    last_ids: set[str] = set()
    for s, at in zip(scans, times, strict=True):
        for ev in s["payload"].get("events") or ():
            if not isinstance(ev, dict) or ev.get("verification") != "structural":
                continue
            eid = str(ev.get("event_id"))
            slugs[eid] = ev.get("slug")
            if at == times[-1]:
                last_ids.add(eid)
            for key in ("yes_all", "no_all"):
                q = ev.get(key)
                size = q.get("size", 0.0) if isinstance(q, dict) else 0.0
                tne = q.get("touch_net_edge") if isinstance(q, dict) else None
                series.setdefault((eid, key), []).append(
                    Observation(at, _profit(q), float(size or 0.0), tne)
                )
    rep.events_observed = len(slugs)
    rep.observations = sum(len(v) for v in series.values())
    for (eid, key), obs in series.items():
        rep.episodes += episodes_from(
            obs,
            event_id=eid,
            slug=slugs.get(eid),
            basket=key,
            last_scan=times[-1],
            in_last_scan=eid in last_ids,
        )
    rep.episodes.sort(key=lambda e: e.first_seen)
    rep.seen_once = sum(1 for e in rep.episodes if e.observations == 1)
    if rep.episodes:
        rep.median_lasted = statistics.median(e.lasted_at_least for e in rep.episodes)
    if rep.scans < 30:
        rep.warnings.append(
            f"Only {rep.scans} scans: persistence figures are anecdotes until many more are recorded."
        )
    return rep
