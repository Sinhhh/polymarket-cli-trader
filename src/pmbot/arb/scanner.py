"""`pmbot arb-scan`: structural price consistency across the outcomes of events.

For each neg-risk event: verify the relation (`arb/relations.py`), and for a
verified one price the YES-on-all and NO-on-all baskets on every outcome's real
asks with fees (`arb/baskets.py`). Each leg's Gamma fee schedule is checked
against the CLOB's first (`polymarket/clob_fees.check_fee_schedule`, the check
that guards AI buys); an unverified leg makes the basket's fee unknown.

Read-only: nothing is ordered, previewed or sized for an order. A scan is
recorded (history event ARB_SCAN) so that later versions can measure how long a
candidate persists across scans.
"""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any, Literal

from ..history.store import ARB_SCAN, history_enabled, record_event
from ..polymarket.clob_fees import check_fee_schedule
from ..polymarket.public import fetch_order_books, list_events, resolve_event
from ..polymarket.types import PmEvent, PmMarket
from .baskets import BasketKind, BasketQuote, LegBook, price_basket
from .relations import EventRelation, Verification, classify_event

Recommendation = Literal["reject", "monitor"]


@dataclass
class ArbRow:
    event_id: str
    slug: str | None
    title: str
    outcomes: int
    verification: Verification
    reasons: list[str]
    risks: list[str]
    end_date: str | None  # the latest outcome end date
    days_to_end: float | None
    yes_all: BasketQuote | None = None
    no_all: BasketQuote | None = None
    best: BasketKind | None = None  # the basket with the larger net profit
    yearly_return: float | None = None  # simple: profit / cost × 365 / days
    recommendation: Recommendation = "reject"
    why: str = ""


@dataclass
class ArbScanReport:
    scanned_at: str
    events_checked: int
    neg_risk_events: int
    structural: int
    monitor: int
    rows: list[ArbRow] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)


def _latest_end(ms: list[PmMarket]) -> str | None:
    ends = [m.end_date for m in ms if m.end_date]
    return max(ends) if ends else None


def _days(end: str | None, now: datetime) -> float | None:
    if not end:
        return None
    try:
        t = datetime.fromisoformat(end.replace("Z", "+00:00"))
    except ValueError:
        return None
    if t.tzinfo is None:
        t = t.replace(tzinfo=UTC)
    return (t - now).total_seconds() / 86400


def _fee_reason(ev: PmEvent, outcomes: list[PmMarket]) -> str | None:
    if ev.neg_risk_fee_bips:
        return f"event negRiskFeeBips = {ev.neg_risk_fee_bips:g}, semantics unaudited"
    for m in outcomes:
        chk = check_fee_schedule(m)
        if not chk.verified:
            return f"{m.group_item_title or m.slug}: {chk.detail}"
    return None


def price_event(ev: PmEvent, rel: EventRelation, now: datetime) -> ArbRow:
    end = _latest_end(rel.outcomes)
    row = ArbRow(
        event_id=ev.id,
        slug=ev.slug,
        title=ev.title,
        outcomes=len(rel.outcomes),
        verification=rel.verification,
        reasons=rel.reasons,
        risks=rel.risks,
        end_date=end,
        days_to_end=_days(end, now),
    )
    if not rel.verified:
        row.why = rel.reasons[0]
        return row
    outs = rel.outcomes
    ids = [a for m in outs for a in (m.yes.asset_id, m.no.asset_id) if a]
    books = fetch_order_books(ids)
    fee_reason = _fee_reason(ev, outs)

    def legs(side: Literal["yes", "no"]) -> list[LegBook]:
        out = []
        for m in outs:
            asset = (m.yes if side == "yes" else m.no).asset_id
            book = books.get(asset or "")
            out.append(
                LegBook(
                    market_id=m.id,
                    label=m.group_item_title or m.slug or m.id,
                    asks=book.asks if book else [],
                    fee=m.fee,
                    min_order_size=m.min_order_size,
                )
            )
        return out

    row.yes_all = price_basket("yes_all", legs("yes"), fee_unknown_reason=fee_reason)
    row.no_all = price_basket("no_all", legs("no"), fee_unknown_reason=fee_reason)
    priced = [q for q in (row.yes_all, row.no_all) if q.profit is not None]
    best = max(priced, key=lambda q: q.profit or 0.0, default=None)
    if fee_reason:
        row.why = f"fee unknown: {fee_reason}"
    elif best is None or (best.profit or 0) <= 0:
        row.why = "no basket at a positive net edge"
    elif best.below_min_size:
        row.best, row.why = best.kind, "below an outcome's minimum order size"
    else:
        row.best = best.kind
        row.recommendation = "monitor"
        row.why = "positive net edge on the current books: measure persistence before any test"
        if best.cost and row.days_to_end and row.days_to_end > 0:
            row.yearly_return = round(
                (best.profit or 0) / best.cost * 365 / row.days_to_end, 6
            )
    return row


def run_arb_scan(
    db: sqlite3.Connection, *, limit: int = 50, event_ref: str | None = None
) -> ArbScanReport:
    now = datetime.now(UTC)
    events = [resolve_event(event_ref)] if event_ref else list_events(limit=limit)
    rows: list[ArbRow] = []
    neg = [e for e in events if e.neg_risk]
    for ev in neg:
        rel = classify_event(ev)
        if rel.verified and not event_ref:
            # The list endpoint's nested markets may be partial: verify on the full event.
            ev = resolve_event(ev.id)
            rel = classify_event(ev)
        rows.append(price_event(ev, rel, now))
    rows.sort(
        key=lambda r: (
            r.recommendation != "monitor",
            r.verification != "structural",
            (
                -max((q.profit or 0.0) for q in (r.yes_all, r.no_all) if q)
                if r.yes_all
                else 0.0
            ),
        )
    )
    rep = ArbScanReport(
        scanned_at=now.isoformat(timespec="seconds"),
        events_checked=len(events),
        neg_risk_events=len(neg),
        structural=sum(1 for r in rows if r.verification == "structural"),
        monitor=sum(1 for r in rows if r.recommendation == "monitor"),
        rows=rows,
    )
    if event_ref and not neg:
        rep.warnings.append(
            "This event is not neg-risk: no structural relation to check."
        )
    if history_enabled():
        err = record_event(db, ARB_SCAN, None, _record(rep))
        if err:
            rep.warnings.append(err)
    return rep


def _quote_record(q: BasketQuote | None) -> dict[str, Any] | None:
    if q is None:
        return None
    return {
        "touch_gross_edge": q.touch_gross_edge,
        "touch_net_edge": q.touch_net_edge,
        "size": q.size,
        "cost": q.cost,
        "profit": q.profit,
        "fee_source": q.fee_source,
        "depth_limited": q.depth_limited,
    }


def _record(rep: ArbScanReport) -> dict[str, Any]:
    """Compact: enough to see later whether a candidate was still there."""
    return {
        "scanned_at": rep.scanned_at,
        "events_checked": rep.events_checked,
        "events": [
            {
                "event_id": r.event_id,
                "slug": r.slug,
                "outcomes": r.outcomes,
                "verification": r.verification,
                "recommendation": r.recommendation,
                "yes_all": _quote_record(r.yes_all),
                "no_all": _quote_record(r.no_all),
            }
            for r in rep.rows
            if r.verification == "structural"
        ],
        "unverified": sum(1 for r in rep.rows if r.verification != "structural"),
    }
