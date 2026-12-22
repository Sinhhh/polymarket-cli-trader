"""Which events have outcomes whose prices are tied together by structure.

v0.7.0 verifies one relation only: the outcomes of a neg-risk event that is not
augmented, with every outcome open and tradable, are mutually exclusive and
exhaustive, so exactly one resolves YES. Every other event is reported with the
reasons it is not verified, and is never priced as a basket.

Grouping comes from Gamma (`event_id`); nothing is inferred from wording.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Literal

from ..polymarket.normalize import is_tradable
from ..polymarket.types import PmEvent, PmMarket

Verification = Literal["structural", "unverified"]


@dataclass
class EventRelation:
    event_id: str
    slug: str | None
    title: str
    relation: Literal["exactly_one", "none"]
    verification: Verification
    outcomes: list[PmMarket] = field(default_factory=list)
    reasons: list[str] = field(default_factory=list)  # why it is not verified
    # Not a reason to reject; reported as resolution risk.
    risks: list[str] = field(default_factory=list)

    @property
    def verified(self) -> bool:
        return self.verification == "structural"


def classify_event(ev: PmEvent) -> EventRelation:
    """Verify (or not) that exactly one outcome of `ev` resolves YES."""
    reasons: list[str] = []
    risks: list[str] = []
    ms = ev.markets
    if ev.neg_risk is not True:
        reasons.append("not a neg-risk event: outcomes are not known to be exclusive")
    if ev.neg_risk_augmented is None:
        reasons.append("augmented flag not reported: outcomes may not be exhaustive")
    elif ev.neg_risk_augmented:
        reasons.append(
            "augmented neg-risk event: placeholder or 'Other' outcomes may exist "
            "and outcomes may be added, so they are not known to be exhaustive"
        )
    if len(ms) < 2:
        reasons.append(f"{len(ms)} outcome market(s): nothing to compare")
    closed = sum(1 for m in ms if m.closed)
    if closed:
        reasons.append(
            f"{closed} of {len(ms)} outcomes already closed: the open ones are "
            "not checked to be exhaustive"
        )
    untradable = sum(1 for m in ms if not m.closed and not is_tradable(m))
    if untradable:
        reasons.append(f"{untradable} outcome(s) inactive or not accepting orders")
    if any(not m.neg_risk for m in ms):
        reasons.append("an outcome market is not flagged neg-risk")
    resolving = sum(
        1
        for m in ms
        if not m.closed and (m.uma_resolution_status or m.resolution_status)
    )
    if resolving:
        reasons.append(
            f"resolution in progress on {resolving} open outcome(s): prices reflect "
            "a pending outcome, not exclusivity"
        )
    if ev.cumulative_markets:
        reasons.append("cumulative markets: outcomes are nested, not exclusive")

    ends = {m.end_date[:10] for m in ms if m.end_date}
    if len(ends) > 1:
        risks.append(f"outcomes end on {len(ends)} different dates")
    if any(m.end_date is None for m in ms):
        risks.append("an outcome has no end date")
    risks.append("a 50-50 or disputed resolution changes the payoff")

    return EventRelation(
        event_id=ev.id,
        slug=ev.slug,
        title=ev.title,
        relation="exactly_one" if not reasons else "none",
        verification="structural" if not reasons else "unverified",
        outcomes=list(ms),
        reasons=reasons,
        risks=risks,
    )
