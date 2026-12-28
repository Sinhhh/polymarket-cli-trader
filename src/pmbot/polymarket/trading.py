"""Authenticated trading through polymarket-client's SecureClient.

The SDK handles everything protocol-specific: L1 (EIP-712) auth to derive CLOB
API keys, L2 HMAC headers, order signing for V1 (CTF token) and V2 (position ID)
markets, tick-size/neg-risk/fee metadata, and wallet types
(Deposit Wallet by default, or an explicit EOA / Poly Proxy / Poly Safe).

Nothing here enforces risk limits — callers must go through
pmbot/trading/orders.py, the single chokepoint that applies the mandate.
"""

from __future__ import annotations

import os
from collections.abc import Callable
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
            or "Trading is not configured: set POLYMARKET_PRIVATE_KEY (run `pmbot init`), or drop --live to use the paper ledger."
        )


class OrderNotSentError(Exception):
    """Signing or recording an order failed: nothing was sent to the exchange."""


class NoWalletError(Exception):
    """The key has no wallet yet, or that cannot be read."""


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


def _client_args() -> dict[str, Any]:
    pk = (os.environ.get("POLYMARKET_PRIVATE_KEY") or "").strip()
    if not pk:
        raise TradingNotConfiguredError()
    problem = private_key_problem()
    if problem:
        raise TradingNotConfiguredError(problem)
    return {
        "private_key": pk if pk.startswith("0x") else f"0x{pk}",
        "wallet": (os.environ.get("POLYMARKET_WALLET") or "").strip() or None,
        "credentials": _env_creds(),
    }


def secure_client() -> Any:
    """Created lazily and cached; a failed creation is not cached, so fixing config and
    retrying works. Never give it the relayer key: with one, the SDK deploys a Deposit
    Wallet here for a private key that has none, even for a read."""
    global _secure
    if _secure is None:
        args = _client_args()
        from polymarket import SecureClient

        _secure = SecureClient.create(**args)
    return _secure


def _relayer_key() -> Any:
    """The key that lets Polymarket's relayer send transactions, or None."""
    key = (os.environ.get("POLYMARKET_RELAYER_API_KEY") or "").strip()
    address = (os.environ.get("POLYMARKET_RELAYER_API_KEY_ADDRESS") or "").strip()
    if not (key or address):
        return None
    from polymarket.auth import RelayerApiKey
    from polymarket.errors import UserInputError

    try:
        if key and address:
            return RelayerApiKey(key=key, address=address)
    except UserInputError:
        pass  # its message holds the value, which may be the key in the wrong place
    raise TradingNotConfiguredError(
        "Set both POLYMARKET_RELAYER_API_KEY and POLYMARKET_RELAYER_API_KEY_ADDRESS "
        "(the 0x address that owns the key)"
    )


def existing_wallet_client(*, to_change: bool) -> Any:
    """A client for `pmbot approve` alone, which closes it: NoWalletError when the
    wallet does not exist, and nothing was created.

    With `to_change` it holds the relayer key. It is never the client of
    `secure_client`: with that key, the SDK deploys a wallet for any command."""
    args = _client_args()
    key = _relayer_key() if to_change else None
    from polymarket import SecureClient
    from polymarket._internal.actions.relayer.deployed import fetch_deployed_sync
    from polymarket.clients.secure import _relayer_transaction_type_for_wallet

    client = SecureClient._create(**args, api_key=key)
    try:
        ctx = client._ctx
        if ctx.wallet_type == "EOA":
            return client  # its own wallet, and it sends its own transactions
        if not fetch_deployed_sync(
            ctx.relayer,
            address=str(ctx.wallet),
            type=_relayer_transaction_type_for_wallet(ctx.wallet_type),
        ):
            raise NoWalletError(
                f"No wallet exists at {ctx.wallet} for this key, and pmbot does not "
                "create one here. Set POLYMARKET_WALLET if yours has another address."
            )
        if to_change and key is None:
            raise TradingNotConfiguredError(
                "Polymarket's relayer sends this wallet's transactions, and needs a key: "
                "set POLYMARKET_RELAYER_API_KEY and POLYMARKET_RELAYER_API_KEY_ADDRESS "
                "(polymarket.com → Settings → API Keys → Relayer API Keys)"
            )
    except (NoWalletError, TradingNotConfiguredError):
        client.close()
        raise
    except Exception as e:
        client.close()
        raise NoWalletError(
            f"Cannot read whether the wallet {client.wallet} exists ({type(e).__name__}: {e})"
        ) from e
    return client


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


_ORDER_FIELDS = [
    {"name": "salt", "type": "uint256"},
    {"name": "maker", "type": "address"},
    {"name": "signer", "type": "address"},
    {"name": "tokenId", "type": "uint256"},
    {"name": "makerAmount", "type": "uint256"},
    {"name": "takerAmount", "type": "uint256"},
    {"name": "side", "type": "uint8"},
    {"name": "signatureType", "type": "uint8"},
    {"name": "timestamp", "type": "uint256"},
    {"name": "metadata", "type": "bytes32"},
    {"name": "builder", "type": "bytes32"},
]
_DOMAIN_FIELDS = [
    {"name": "name", "type": "string"},
    {"name": "version", "type": "string"},
    {"name": "chainId", "type": "uint256"},
    {"name": "verifyingContract", "type": "address"},
]
_SMART_WALLET = 3  # signature type whose signature carries the domain it is for


def order_hash(signed: Any, contracts: Any) -> str | None:
    """The EIP-712 hash of a signed order: its id on the exchange, known before it
    is sent. The SDK does not say which exchange contract it signed for, so each is
    tried and the signature decides. None when it confirms none of them: an SDK that
    signs another way must not give a wrong id. `contracts` is the SDK's environment
    config (addresses and chain id)."""
    from eth_account import Account
    from eth_account.messages import encode_typed_data
    from eth_utils.crypto import keccak

    message = {
        "salt": signed.salt,
        "maker": signed.maker,
        "signer": signed.signer,
        "tokenId": int(signed.token_id),
        "makerAmount": signed.maker_amount,
        "takerAmount": signed.taker_amount,
        "side": 0 if signed.side == "BUY" else 1,
        "signatureType": signed.signature_type,
        "timestamp": signed.timestamp,
        "metadata": signed.metadata,
        "builder": signed.builder,
    }
    for contract, version in (
        (contracts.standard_exchange, "2"),
        (contracts.neg_risk_exchange, "2"),
        (contracts.exchange_v3, "3"),
    ):
        try:
            m = encode_typed_data(
                full_message={
                    "types": {"EIP712Domain": _DOMAIN_FIELDS, "Order": _ORDER_FIELDS},
                    "primaryType": "Order",
                    "domain": {
                        "name": "Polymarket CTF Exchange",
                        "version": version,
                        "chainId": contracts.chain_id,
                        "verifyingContract": contract,
                    },
                    "message": message,
                }
            )
            if signed.signature_type == _SMART_WALLET:
                ours = m.header.hex() + m.body.hex() in str(signed.signature)
            else:
                signer = Account.recover_message(m, signature=signed.signature)
                ours = signer.lower() == str(signed.signer).lower()
        except Exception:  # noqa: BLE001 — not this one
            continue
        if ours:
            return "0x" + keccak(b"\x19" + m.version + m.header + m.body).hex()
    return None


def _known_id(client: Any, signed: Any) -> str | None:
    try:
        return order_hash(signed, client.environment._config)
    except Exception:  # noqa: BLE001 — without an id, `sync` searches for the order
        return None


def _post(client: Any, signed: Any) -> Any:
    """Send a signed order once."""
    from polymarket._internal.actions.orders.place import _post_order_sync

    return _post_order_sync(client, signed)


def _sign_record_send(
    sign: Callable[[Any], Any], before_send: Callable[[str | None], None] | None
) -> PmOrderResult:
    """Sign, `before_send`, send: once. `before_send` gets the order's id (None: not
    known) and raises to stop it. OrderNotSentError proves that nothing was sent.

    Unlike the SDK's own place_*_order, a refusal for a missing allowance is the end:
    that one grants an unlimited allowance and sends again (roadmap v0.14)."""
    try:
        client = secure_client()
        signed = sign(client)
        if before_send is not None:
            before_send(_known_id(client, signed))
    except (TradingNotConfiguredError, OrderNotSentError):
        raise
    except Exception as e:
        raise OrderNotSentError(f"{type(e).__name__}: {e}") from e
    return to_result(_post(client, signed))


def place_limit_order(
    *,
    asset_id: str,
    side: Literal["buy", "sell"],
    price: float,
    shares: float,
    post_only: bool = False,
    expiration: int | None = None,
    before_send: Callable[[str | None], None] | None = None,
) -> PmOrderResult:
    """`expiration` (unix seconds, ≥ 3 minutes ahead) makes the order GTD instead of GTC."""
    return _sign_record_send(
        lambda client: client.create_limit_order(
            asset_id=asset_id,
            side="BUY" if side == "buy" else "SELL",
            price=str(price),
            size=str(shares),
            post_only=post_only,
            expiration=expiration,
        ),
        before_send,
    )


def place_market_order(
    *,
    asset_id: str,
    side: Literal["buy", "sell"],
    amount: float,
    price_limit: float,
    all_or_nothing: bool = False,
    before_send: Callable[[str | None], None] | None = None,
) -> PmOrderResult:
    """BUY: `amount` is dollars to spend, capped at `price_limit`. SELL: `amount` is shares, floored at `price_limit`."""
    order_type = "FOK" if all_or_nothing else "FAK"

    def sign(client: Any) -> Any:
        if side == "buy":
            return client.create_market_order(
                asset_id=asset_id,
                side="BUY",
                amount=str(amount),
                max_price=str(price_limit),
                order_type=order_type,
            )
        return client.create_market_order(
            asset_id=asset_id,
            side="SELL",
            shares=str(amount),
            min_price=str(price_limit),
            order_type=order_type,
        )

    return _sign_record_send(sign, before_send)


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
