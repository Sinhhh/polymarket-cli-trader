"""The exchange's own fee parameters for a market, read through the SDK.

pmbot prices fees from the Gamma fee schedule (`PmMarket.fee`). The SDK's
order path prices them from the CLOB market info instead
(`/clob-markets/{condition_id}`, field `fd` = rate and exponent; no `fd` means
rate 0). Before an AI BUY is sized net of fees, the two must agree: net Kelly
is only as right as the fee it subtracts.

`polymarket-client` 0.24 reads that field only internally
(`polymarket._internal.actions.orders.market_data.fetch_platform_fee_info_sync`).
This module is the one place pmbot touches it; the dependency is pinned
(`>=0.24,<0.25`), and any failure — an SDK change included — is reported as
"unavailable", so callers fail closed.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal

from ..polymarket.public import public_client
from ..polymarket.types import FeeParams, PmMarket

TOLERANCE = 1e-9


def clob_fee_params(condition_id: str) -> FeeParams:
    """The CLOB's fee parameters for a market. Raises on any failure."""
    from polymarket._internal.actions.orders.market_data import (
        fetch_platform_fee_info_sync,
    )

    info = fetch_platform_fee_info_sync(
        public_client()._ctx,
        condition_id=condition_id,  # type: ignore[arg-type]  # a NewType of str
    )
    return FeeParams(rate=float(info.rate), exponent=float(info.exponent))


def same_fee(a: FeeParams, b: FeeParams) -> bool:
    """Same taker fee at every price: equal rates and exponents, or both zero."""
    if a.rate <= TOLERANCE and b.rate <= TOLERANCE:
        return True
    return (
        abs(a.rate - b.rate) <= TOLERANCE and abs(a.exponent - b.exponent) <= TOLERANCE
    )


FeeCheckStatus = Literal[
    "match", "mismatch", "gamma_unknown", "no_condition_id", "clob_unavailable"
]


@dataclass
class FeeCheck:
    """Gamma's fee schedule (what pmbot sizes with) against the CLOB's."""

    status: FeeCheckStatus
    gamma: FeeParams | None
    clob: FeeParams | None
    detail: str | None  # why it cannot be trusted; None on a match

    @property
    def verified(self) -> bool:
        return self.status == "match"


def check_fee_schedule(market: PmMarket) -> FeeCheck:
    """Compare the market's Gamma schedule with the CLOB's. Never raises."""
    gamma = market.fee
    if gamma is None:
        return FeeCheck("gamma_unknown", None, None, "fee schedule unknown on Gamma")
    if not market.condition_id:
        return FeeCheck(
            "no_condition_id",
            gamma,
            None,
            "market has no condition id: the CLOB fee schedule cannot be read",
        )
    try:
        clob = clob_fee_params(market.condition_id)
    except Exception as e:  # noqa: BLE001 — unavailable means unverified
        return FeeCheck(
            "clob_unavailable",
            gamma,
            None,
            f"CLOB fee schedule unavailable ({type(e).__name__}: {e})",
        )
    if same_fee(gamma, clob):
        return FeeCheck("match", gamma, clob, None)
    return FeeCheck(
        "mismatch",
        gamma,
        clob,
        f"Gamma fee schedule (rate {gamma.rate:g}, exponent {gamma.exponent:g}) "
        f"differs from the CLOB's (rate {clob.rate:g}, exponent {clob.exponent:g})",
    )


def fee_schedule_mismatch(market: PmMarket) -> str | None:
    """None when the Gamma schedule pmbot sizes with matches the CLOB's; else why
    it cannot be trusted. Never raises."""
    return check_fee_schedule(market).detail
