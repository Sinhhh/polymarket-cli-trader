"""The one place that turns fee data into dollars. Everything that prices a fee
(paper fills, live fills booked at submission or by `sync`, and the edge net
of fees in `analyze` and `scan`) calls this module; there is no second fee model.

Model (see docs/architecture/fees.md for the SDK audit behind it):

    fee of one match = round(shares × rate × (p × (1 − p)) ^ exponent, 5)

in dollars, charged to the taker. A maker pays nothing when the schedule is
`taker_only`, and is charged like a taker otherwise (conservative: the
per-fill maker rule is unverified). Rebates are never credited.

A fee is `estimated` when computed here and `unknown` when the market's schedule
is unknown. An unknown fee is None, never 0. `actual` is reserved for an
exchange-reported per-fill amount, which the SDK does not provide today."""

from __future__ import annotations

import json
from collections.abc import Iterable
from dataclasses import dataclass, field
from typing import Any, Literal

from ..polymarket.types import FeeParams

Role = Literal["taker", "maker"]
FeeSource = Literal["actual", "estimated", "unknown"]

FEE_DECIMALS = 5  # per match (exchange docs as quoted by two references; unverified)


def fee_per_share(params: FeeParams, price: float, role: Role = "taker") -> float:
    """Fee in dollars per share at one price, unrounded: for pricing an edge.
    Booking a fill uses `match_fee`, which rounds per match."""
    if not 0 < price < 1 or params.rate <= 0:
        return 0.0
    if role == "maker" and params.taker_only:
        return 0.0
    return params.rate * (price * (1.0 - price)) ** params.exponent


def match_fee(
    params: FeeParams, *, shares: float, price: float, role: Role = "taker"
) -> float:
    """Fee in dollars of one match at one price."""
    if shares <= 0:
        return 0.0
    return round(shares * fee_per_share(params, price, role), FEE_DECIMALS)


@dataclass
class FeeQuote:
    """The fee of one fill (possibly several matches), with where it came from."""

    fee: float | None
    source: FeeSource
    detail: dict[str, Any] = field(default_factory=dict)

    def detail_json(self) -> str | None:
        return json.dumps(self.detail, sort_keys=True) if self.detail else None


UNKNOWN = FeeQuote(None, "unknown", {"reason": "no fee schedule for this market"})


def fill_fee(
    params: FeeParams | None,
    matches: Iterable[tuple[float, float, Role]],
    *,
    role_assumed: bool = False,
    extra: dict[str, Any] | None = None,
) -> FeeQuote:
    """Fee of a fill made of `matches` = (shares, price, role) — one per level or
    trade leg, each charged and rounded on its own, as the exchange charges per
    match."""
    if params is None:
        return FeeQuote(None, "unknown", {"reason": "no fee schedule", **(extra or {})})
    legs = list(matches)
    fee = round(
        sum(match_fee(params, shares=s, price=p, role=r) for s, p, r in legs),
        FEE_DECIMALS,
    )
    roles = sorted({r for _, _, r in legs})
    detail: dict[str, Any] = {
        **params.to_json(),
        "roles": roles,
        **({"role_assumed": True} if role_assumed else {}),
        **(extra or {}),
    }
    return FeeQuote(fee, "estimated", detail)


def params_from_json(raw: str | None) -> FeeParams | None:
    """FeeParams stored on an orders row (None = unknown at order time)."""
    if not raw:
        return None
    try:
        return FeeParams.from_json(json.loads(raw))
    except (ValueError, KeyError, TypeError):
        return None


def params_to_json(params: FeeParams | None) -> str | None:
    return json.dumps(params.to_json(), sort_keys=True) if params else None


def fee_total(fills: list[dict[str, Any]]) -> tuple[float | None, str]:
    """(sum of the known fees, overall source) of fill rows: 'none' when there
    are no fills, 'unknown' when any fee is unknown, 'actual' when all are."""
    if not fills:
        return None, "none"
    known = [f["fee"] for f in fills if f["fee"] is not None]
    total = round(sum(known), FEE_DECIMALS) if known else None
    if len(known) < len(fills):
        return total, "unknown"
    sources = {f["fee_source"] for f in fills}
    return total, "actual" if sources == {"actual"} else "estimated"
