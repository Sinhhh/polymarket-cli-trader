"""Domain model used everywhere in the bot. Converted from the SDK's models at the
boundary (normalize.py) so the rest of the code does plain float math. Prices
are probabilities in [0, 1]; money is in dollars (pUSD)."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Literal

Side = Literal["yes", "no"]


@dataclass(frozen=True)
class FeeParams:
    """A market's trading-fee schedule (Gamma `trading.fee_schedule`). The fee of
    one match is `shares × rate × (p(1−p))^exponent` in dollars, charged to the
    taker, and also to the maker unless `taker_only` (see trading/fees.py and
    docs/architecture/fees.md). A market with fees disabled has rate 0."""

    rate: float
    exponent: float = 1.0
    taker_only: bool = True
    rebate_rate: float = 0.0

    def to_json(self) -> dict[str, Any]:
        return {
            "rate": self.rate,
            "exponent": self.exponent,
            "taker_only": self.taker_only,
            "rebate_rate": self.rebate_rate,
        }

    @classmethod
    def from_json(cls, d: dict[str, Any]) -> FeeParams:
        return cls(
            float(d["rate"]),
            float(d.get("exponent", 1.0)),
            bool(d.get("taker_only", True)),
            float(d.get("rebate_rate", 0.0)),
        )


NO_FEES = FeeParams(rate=0.0)


@dataclass
class PmOutcome:
    label: str
    # Exchange asset to trade: the position ID on V2 markets, the CTF token ID on V1.
    asset_id: str | None
    price: float | None


@dataclass
class PmMarket:
    id: str
    slug: str | None
    condition_id: str | None
    question: str
    description: str | None
    category: str | None
    tags: list[str]
    event_id: str | None
    event_slug: str | None
    event_title: str | None
    group_item_title: str | None
    end_date: str | None
    active: bool
    closed: bool
    accepting_orders: bool
    neg_risk: bool
    protocol_version: int | None
    yes: PmOutcome
    no: PmOutcome
    best_bid: float | None  # YES side
    best_ask: float | None  # YES side
    last_trade_price: float | None
    spread: float | None
    one_day_price_change: float | None
    volume: float
    volume_24h: float
    liquidity: float
    tick_size: float | None
    min_order_size: float | None
    resolution_source: str | None
    # Resolution metadata, kept for point-in-time evaluation. closed_time is when
    # the market actually closed (not when pmbot noticed); the statuses are the
    # exchange's own (V2 `resolution_status`, legacy UMA lifecycle).
    closed_time: str | None = None
    resolution_status: str | None = None
    uma_resolution_status: str | None = None
    # When the underlying event starts (sports markets only: `sports.game_start_time`).
    # Not the market's `start_date`, which is when the market was created.
    event_start: str | None = None
    # Trading-fee schedule; None = unknown (fees enabled without a schedule, or
    # no fee metadata at all). Never read as "no fees".
    fee: FeeParams | None = None
    # Whether it asks for a crypto price (polymarket/categories.py). None = not
    # known: never read as "no".
    asks_crypto_price: bool | None = None


@dataclass
class PmEvent:
    id: str
    slug: str | None
    title: str
    description: str | None
    category: str | None
    end_date: str | None
    active: bool
    closed: bool
    volume: float
    volume_24h: float
    liquidity: float
    markets: list[PmMarket] = field(default_factory=list)
    tags: list[str] = field(default_factory=list)
    # Gamma event trading flags (v0.7 structural checks). None = not reported.
    neg_risk: bool | None = None
    # An augmented neg-risk event can hold placeholder or "Other" outcomes and
    # gain outcomes later: its outcomes are not known to be exhaustive.
    neg_risk_augmented: bool | None = None
    cumulative_markets: bool | None = None
    neg_risk_fee_bips: float | None = None  # semantics unaudited: see arb/baskets.py


@dataclass
class BookLevel:
    price: float
    size: float


@dataclass
class PmOrderBook:
    """Normalized book: bids sorted best (highest) first, asks best (lowest) first."""

    asset_id: str
    bids: list[BookLevel]
    asks: list[BookLevel]
    best_bid: float | None
    best_ask: float | None
    mid: float | None
    spread: float | None
    timestamp: float | None


@dataclass
class PmPosition:
    asset_id: str
    condition_id: str
    title: str
    slug: str | None
    outcome: str
    size: float
    avg_price: float
    current_price: float
    current_value: float
    cost_basis: float
    unrealized_pnl: float
    realized_pnl: float
    redeemable: bool
    end_date: str | None


@dataclass
class PmBalance:
    cash: float  # spendable collateral (pUSD), dollars
    positions_value: float  # mark-to-market value of open positions
    open_exposure: float  # cost basis of open positions — capital at risk
    portfolio_value: float
    open_positions: int


@dataclass
class PmOrderResult:
    order_id: str
    status: str
    making_amount: str | None
    taking_amount: str | None
    raw: Any
    error: str | None = None  # set when the exchange rejected the order (code: message)
