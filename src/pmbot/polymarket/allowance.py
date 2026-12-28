"""What the exchange's contracts may take from the wallet (roadmap v0.14). An order
never changes an allowance: only `pmbot approve` (commands/approve.py) calls
`set_pusd` and `set_tokens`, after a person typed the amount.

Two sources. `read_chain` is what the contracts hold: for `pmbot approve`, and for the
right to sell a token before it is bought. `exchange_funds` are the exchange's own
numbers, which it refuses an order by."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from .trading import secure_client

UNIT = 1_000_000  # pUSD and outcome tokens have 6 decimals
UNLIMITED = (1 << 256) - 1


@dataclass(frozen=True)
class Contract:
    name: str
    address: str
    token: str  # the contract that holds the outcome tokens it trades


@dataclass(frozen=True)
class Allowance:
    contract: Contract
    pusd: int  # base units; buys use it up
    tokens: bool  # every token of `contract.token`, or none


def contracts(config: Any) -> list[Contract]:
    """The exchanges an order of pmbot can go through."""
    ctf = config.conditional_tokens
    return [
        Contract("Ordinary markets", config.standard_exchange, ctf),
        Contract("Exclusive outcomes", config.neg_risk_exchange, ctf),
        Contract("Newer position ids", config.exchange_v3, config.position_manager),
    ]


def contract_for(config: Any, asset_id: str, neg_risk: bool) -> Contract:
    from polymarket._internal.actions.orders.context import (
        resolve_order_exchange_address,
    )

    used = resolve_order_exchange_address(config, asset_id=asset_id, neg_risk=neg_risk)
    return next(c for c in contracts(config) if c.address == used)


def read_chain(client: Any) -> list[Allowance]:
    from polymarket._internal.actions.relayer import calls

    ctx = client._ctx
    config = ctx.environment_config
    known = contracts(config)
    checks: list[Any] = [
        calls.erc20_allowance_call(
            token_address=config.collateral_token,
            owner=ctx.wallet,
            spender=c.address,  # type: ignore[arg-type]
        )
        for c in known
    ] + [
        calls.erc1155_is_approved_for_all_call(
            token_address=c.token,  # type: ignore[arg-type]
            owner=ctx.wallet,
            operator=c.address,  # type: ignore[arg-type]
        )
        for c in known
    ]
    raw = ctx.rpc.eth_call_batch([(str(x.to), x.data) for x in checks])
    pusd, tokens = raw[: len(known)], raw[len(known) :]
    return [
        Allowance(
            c,
            calls.decode_erc20_allowance_result(p),
            calls.decode_erc1155_is_approved_for_all_result(t),
        )
        for c, p, t in zip(known, pusd, tokens, strict=True)
    ]


def set_pusd(client: Any, c: Contract, units: int) -> Any:
    """Replaces the allowance. Returns the transaction, which is not final yet."""
    return client.approve_erc20(
        token_address=client._ctx.environment_config.collateral_token,
        spender_address=c.address,
        amount=units,
    )


def set_tokens(client: Any, c: Contract, allowed: bool) -> Any:
    return client.approve_erc1155_for_all(
        token_address=c.token, operator_address=c.address, approved=allowed
    )


def certainly_failed(error: Exception, *, submitted: bool) -> bool:
    """The change had no effect. Of any other error the outcome is not known. Once
    `submitted`, only the end of the transaction itself proves it: a refused question
    about its state does not."""
    from polymarket import errors as pe
    from polymarket._internal.eoa.rpc import JsonRpcCallError

    if isinstance(error, pe.TransactionFailedError):
        return True
    if submitted:
        return False
    if isinstance(error, JsonRpcCallError):
        # A wallet that pays its own gas talks to a node. Only the last call sends, and
        # some of its refusals ("already known") mean that the transaction is there.
        return (
            error.method != "eth_sendRawTransaction"
            or "insufficient funds" in error.message.lower()
        )
    if isinstance(error, pe.RequestRejectedError):
        return 400 <= error.status < 500 and error.status != 408
    return isinstance(
        error,
        (
            pe.UserInputError,
            pe.SigningError,
            pe.CancelledSigningError,
            pe.RateLimitError,
        ),
    )


# ── What an order needs ───────────────────────────────────────────────────────


@dataclass(frozen=True)
class Funds:
    """Dollars for a BUY, shares for a SELL, as the exchange sees them."""

    balance: float
    allowance: float

    def short(self, need: float) -> tuple[bool, bool]:
        """(balance, allowance) below `need`. Half a unit is float noise."""
        need -= 0.5 / UNIT
        return self.balance < need, self.allowance < need


def exchange_funds(
    action: str, asset_id: str, neg_risk: bool, need: float, *, balance: bool = True
) -> Funds:
    """The exchange keeps a copy that can be behind: when it is short of `need`, it is
    asked to read the chain, and then once more. Without `balance`, only the allowance
    counts as short."""
    from polymarket._internal.actions import account
    from polymarket._internal.actions.orders.allowance import (
        resolve_order_balance_allowance_target,
    )
    from polymarket._internal.wallet import signature_type_for
    from polymarket.errors import RequestRejectedError

    client = secure_client()
    ctx = client._ctx
    spender = contract_for(ctx.environment_config, asset_id, neg_risk).address.lower()
    kind, token = resolve_order_balance_allowance_target(
        side="BUY" if action == "buy" else "SELL", asset_id=asset_id  # type: ignore[arg-type]
    )

    def read() -> Funds:
        r = client.get_balance_allowance(asset_type=kind, asset_id=token)
        allowed = {str(k).lower(): int(v) for k, v in r.allowances.items()}
        return Funds(int(r.balance) / UNIT, allowed.get(spender, 0) / UNIT)

    funds = read()
    short_balance, short_allowance = funds.short(need)
    if not short_allowance and not (balance and short_balance):
        return funds
    path, params = account.build_update_balance_allowance_request(
        asset_type=kind,
        asset_id=token,
        signature_type=signature_type_for(ctx.wallet_type),
    )
    try:
        ctx.secure_clob.get_bytes(path, params=params)
    except RequestRejectedError as e:
        if e.status != 404:  # as the SDK does: this host has no refresh, read anyway
            raise
    return read()


def buy_problem(asset_id: str, neg_risk: bool, dollars: float) -> str | None:
    """Why the allowances do not carry this BUY, or None. A token that could not be
    sold again is not bought. What cannot be read counts as missing.

    The right to sell is read from the chain: what the exchange reports for a token
    that the wallet never held is not known."""
    try:
        pusd = exchange_funds("buy", asset_id, neg_risk, dollars, balance=False)
        client = secure_client()
        c = contract_for(client._ctx.environment_config, asset_id, neg_risk)
        may_sell = next(x.tokens for x in read_chain(client) if x.contract == c)
    except Exception as e:  # noqa: BLE001 — unknown is a refusal
        return (
            f"the allowances cannot be read ({type(e).__name__}). "
            "`pmbot approve` shows them"
        )
    if pusd.short(dollars)[1]:
        return (
            f"the exchange may take ${pusd.allowance:.2f} of pUSD, this order needs up "
            f"to ${dollars:.2f}. Run `pmbot approve --amount <dollars>`"
        )
    if not may_sell:
        return (
            "the exchange may not take this market's tokens, so the position could not "
            "be sold. Run `pmbot approve --amount <dollars>`"
        )
    return None


def refused_for_funds(message: str) -> bool:
    """The exchange has one message for a missing balance and a missing allowance."""
    m = message.lower()
    return any(
        s in m
        for s in (
            "not enough balance",
            "balance is not enough",
            "allowance is not enough",
        )
    )


def why_refused(action: str, asset_id: str, neg_risk: bool, need: float) -> str:
    """After such a refusal: which one was missing. Words only: the order stays
    rejected whatever this finds, and it never raises."""
    try:
        f = exchange_funds(action, asset_id, neg_risk, need)
    except Exception as e:  # noqa: BLE001
        return (
            f"pmbot could not read which one is missing ({type(e).__name__}); "
            "`pmbot approve` shows the allowances"
        )

    def amount(n: float) -> str:
        return f"${n:.2f}" if action == "buy" else f"{n:g} shares"

    short_balance, short_allowance = f.short(need)
    out = []
    if short_balance:
        out.append(
            f"the wallet is {amount(need - f.balance)} short: "
            f"it has {amount(f.balance)}, the order needs {amount(need)}"
        )
    if short_allowance:
        may = f"the allowance is {amount(f.allowance)}, the order needs {amount(need)}"
        if action == "sell":
            may = "there is no allowance for the exchange to take this market's tokens"
        out.append(f"{may}: run `pmbot approve --amount <dollars>`")
    return "; ".join(out) or (
        "balance and allowance both look sufficient, so the cause is not known: resting "
        "orders may hold part of it. Run `pmbot sync` and look at `pmbot orders`"
    )
