"""Authenticated trading through polymarket-client's SecureClient.

The SDK handles everything protocol-specific: L1 (EIP-712) auth to derive CLOB
API keys, L2 HMAC headers, order signing for V1 (CTF token) and V2 (position ID)
markets, tick-size/neg-risk/fee metadata, pUSD allowances, and wallet types
(Deposit Wallet by default, or an explicit EOA / Poly Proxy / Poly Safe).

Nothing here enforces risk limits — callers must go through
pmbot/trading/orders.py, the single chokepoint that applies the mandate.
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from typing import Any, Literal

from ..utils.env import private_key_problem
from .normalize import num
from .public import list_wallet_positions
from .types import PmBalance, PmOrderResult


class TradingNotConfiguredError(Exception):
    def __init__(self, message: str | None = None) -> None:
        super().__init__(
            message
            or "Trading is not configured: set POLYMARKET_PRIVATE_KEY (run `pmbot init`), or enable paper mode with PM_BOT_PAPER=true."
        )


_secure: Any = None


def _env_creds() -> Any:
    key = (os.environ.get("POLYMARKET_API_KEY") or "").strip()
    secret = (os.environ.get("POLYMARKET_API_SECRET") or "").strip()
    passphrase = (os.environ.get("POLYMARKET_API_PASSPHRASE") or "").strip()
    if not (key and secret and passphrase):
        return None
    from polymarket.models.clob.api_key import ApiKeyCreds

    return ApiKeyCreds.model_validate(
        {"apiKey": key, "secret": secret, "passphrase": passphrase}
    )


def secure_client() -> Any:
    """Created lazily and cached; a failed creation is not cached, so fixing config and retrying works."""
    global _secure
    if _secure is None:
        pk = (os.environ.get("POLYMARKET_PRIVATE_KEY") or "").strip()
        if not pk:
            raise TradingNotConfiguredError()
        problem = private_key_problem()
        if problem:
            raise TradingNotConfiguredError(problem)
        from polymarket import SecureClient

        wallet = (os.environ.get("POLYMARKET_WALLET") or "").strip() or None
        _secure = SecureClient.create(
            private_key=pk if pk.startswith("0x") else f"0x{pk}",
            wallet=wallet,
            credentials=_env_creds(),
        )
    return _secure


def account_wallet() -> str:
    return str(secure_client().wallet)


def from_base_units(v: Any) -> float:
    """pUSD collateral is 6-decimal; the CLOB reports balances in base units."""
    return (num(v) or 0.0) / 1e6


def fetch_balance() -> PmBalance:
    client = secure_client()
    bal = client.get_balance_allowance(asset_type="COLLATERAL")
    positions = list_wallet_positions(str(client.wallet))
    cash = from_base_units(bal.balance)
    positions_value = sum(p.current_value for p in positions)
    return PmBalance(
        cash=cash,
        positions_value=positions_value,
        open_exposure=sum(p.cost_basis for p in positions),
        portfolio_value=cash + positions_value,
        open_positions=len(positions),
    )


def to_result(r: Any) -> PmOrderResult:
    """Accepted orders carry order_id/status/amounts; rejections come back as
    RejectedOrder (ok=False, code, message) instead of raising."""
    if getattr(r, "ok", True) is False:
        return PmOrderResult(
            order_id="",
            status="rejected",
            making_amount=None,
            taking_amount=None,
            raw=r,
            error=f"{r.code}: {r.message}",
        )
    making, taking = getattr(r, "making_amount", None), getattr(
        r, "taking_amount", None
    )
    return PmOrderResult(
        order_id=str(getattr(r, "order_id", "") or ""),
        status=str(getattr(r, "status", "unknown")),
        making_amount=None if making is None else str(making),
        taking_amount=None if taking is None else str(taking),
        raw=r,
    )


def place_limit_order(
    *,
    asset_id: str,
    side: Literal["buy", "sell"],
    price: float,
    shares: float,
    post_only: bool = False,
    expiration: int | None = None,
) -> PmOrderResult:
    """`expiration` (unix seconds, ≥ 3 minutes ahead) makes the order GTD instead of GTC."""
    res = secure_client().place_limit_order(
        asset_id=asset_id,
        side="BUY" if side == "buy" else "SELL",
        price=str(price),
        size=str(shares),
        post_only=post_only,
        expiration=expiration,
    )
    return to_result(res)


def place_market_order(
    *,
    asset_id: str,
    side: Literal["buy", "sell"],
    amount: float,
    price_limit: float,
    all_or_nothing: bool = False,
) -> PmOrderResult:
    """BUY: `amount` is dollars to spend, capped at `price_limit`. SELL: `amount` is shares, floored at `price_limit`."""
    order_type = "FOK" if all_or_nothing else "FAK"
    client = secure_client()
    if side == "buy":
        res = client.place_market_order(
            asset_id=asset_id,
            side="BUY",
            amount=str(amount),
            max_price=str(price_limit),
            order_type=order_type,
        )
    else:
        res = client.place_market_order(
            asset_id=asset_id,
            side="SELL",
            shares=str(amount),
            min_price=str(price_limit),
            order_type=order_type,
        )
    return to_result(res)


def cancel_order(order_id: str) -> list[str]:
    res = secure_client().cancel_order(order_id=order_id)
    return [str(x) for x in (res.canceled or ())]


def cancel_all_orders() -> list[str]:
    res = secure_client().cancel_all()
    return [str(x) for x in (res.canceled or ())]


@dataclass
class OpenOrderView:
    id: str
    asset_id: str
    condition_id: str
    side: str
    outcome: str
    price: float
    size: float
    filled: float
    status: str
    created_at: str


def list_open_orders() -> list[OpenOrderView]:
    out: list[OpenOrderView] = []
    for page in secure_client().list_open_orders():
        for o in page.items:
            out.append(
                OpenOrderView(
                    id=o.id,
                    asset_id=str(o.asset_id),
                    condition_id=str(o.condition_id),
                    side=str(o.side),
                    outcome=o.outcome,
                    price=num(o.price) or 0.0,
                    size=num(o.original_size) or 0.0,
                    filled=num(o.size_matched) or 0.0,
                    status=o.status,
                    created_at=o.created_at.isoformat(),
                )
            )
    return out
