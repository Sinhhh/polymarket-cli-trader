"""`pmbot approve`: what the exchange's contracts may take from the wallet, and the only
place that changes it (roadmap v0.14). The typed confirmation stops mistakes. It is not
a security boundary: a program with a shell can type it too. The boundary is that an
agent's environment holds no private key."""

from __future__ import annotations

import sqlite3
from collections.abc import Callable
from typing import Any

from ..cli.parse_args import ArgError, ParsedArgs
from ..db.repo import audit
from ..polymarket import access, allowance
from ..polymarket.allowance import UNIT, UNLIMITED, Allowance
from ..polymarket.trading import existing_wallet_client
from ..utils.fmt import c
from .types import CommandResult

MAX_AMOUNT = 1_000_000.0  # dollars; above it an amount is a limit in name only

# (what, contract, new value): a pUSD amount in base units, or the token permission
Change = tuple[str, Allowance, int]


def handle_approve(
    a: ParsedArgs,
    db: sqlite3.Connection,
    *,
    interactive: bool,
    ask: Callable[[str], str],
) -> CommandResult:
    if a.positionals:
        raise ArgError("Usage: approve [--amount DOLLARS | --revoke]")
    if a.paper:
        raise ArgError("approve shows the real wallet: there is no paper version of it")
    change = a.amount is not None or a.revoke
    if a.amount is not None:
        if a.revoke:
            raise ArgError("Use --amount or --revoke, not both")
        if not 0.01 <= a.amount <= MAX_AMOUNT:
            raise ArgError(
                f"--amount must be between $0.01 and ${MAX_AMOUNT:,.0f}; "
                "--revoke takes the allowances away"
            )
    if change and (a.yes or a.json or not interactive):
        raise ArgError(
            "Changing an allowance needs a person at a terminal, without --yes and --json"
        )

    client = existing_wallet_client(to_change=change)
    try:
        return _run(a, db, client, change, ask)
    finally:
        client.close()


def _run(
    a: ParsedArgs,
    db: sqlite3.Connection,
    client: Any,
    change: bool,
    ask: Callable[[str], str],
) -> CommandResult:
    if a.amount is not None and (why := access.trading_problem(client)):
        raise RuntimeError(f"No new allowances: {why}")
    now = allowance.read_chain(client)
    if not change:
        return _result(client, now)
    units = 0 if a.amount is None else round(a.amount * UNIT)
    todo = _changes(now, units, grant=not a.revoke)
    if not todo:
        return _result(client, now, "Nothing to change.")
    if not _confirmed(client, now, units, a.revoke, ask):
        return _result(client, now, "Nothing was changed.")
    problems = _apply(db, client, todo, stop=not a.revoke)
    try:
        after = allowance.read_chain(client)
    except Exception as e:  # noqa: BLE001 — the changes went out: say so
        raise RuntimeError(
            f"The transactions were sent, but the allowances cannot be read back "
            f"({type(e).__name__}: {e}). Run `pmbot approve` to see them"
        ) from e
    if not problems and _changes(after, units, grant=not a.revoke):
        problems = ["The chain does not show every change yet: run `pmbot approve`"]
    note = "\n".join(c.red(p) for p in problems) or c.green("Done.")
    return _result(client, after, note, 1 if problems else 0)


def _changes(now: list[Allowance], units: int, *, grant: bool) -> list[Change]:
    """Selling is allowed first and taken away last: whatever fails in between, pmbot
    never can buy what it cannot sell."""
    tokens: list[Change] = [
        ("tokens", x, int(grant)) for x in now if x.tokens is not grant
    ]
    pusd: list[Change] = [("pusd", x, units) for x in now if x.pusd != units]
    return tokens + pusd if grant else pusd + tokens


def _confirmed(
    client: Any,
    now: list[Allowance],
    units: int,
    revoke: bool,
    ask: Callable[[str], str],
) -> bool:
    lines = [f"Wallet {client.wallet}", ""]
    for x in now:
        tokens = "no" if revoke else "yes"
        was = "yes" if x.tokens else "no"
        lines += [
            f"  {x.contract.name:<20} {x.contract.address}",
            f"    pUSD    {_dollars(x.pusd)} → {_dollars(units)}",
            f"    tokens  {was if was == tokens else f'{was} → {tokens}'}",
        ]
    if revoke:
        lines += ["", "pmbot can then neither buy nor sell live."]
    else:
        lines += [
            "",
            f"These contracts together may take up to {_dollars(units * len(now))} of "
            "pUSD, and any outcome token you hold.",
        ]
    word = "revoke" if revoke else f"{units / UNIT:.6f}".rstrip("0").rstrip(".")
    lines.append(f"Each change is a transaction on Polygon. Type {word} to go ahead: ")
    typed = ask("\n".join(lines)).strip().lower()
    if revoke:
        return typed == word
    try:
        return round(float(typed.lstrip("$").replace(",", "")) * UNIT) == units
    except (ValueError, OverflowError):
        return False


def _apply(
    db: sqlite3.Connection, client: Any, todo: list[Change], *, stop: bool
) -> list[str]:
    """Send the changes one at a time; what went wrong, in words. With `stop` the first
    problem ends it; a revocation goes on, so that one failure does not keep the rest.
    """
    problems = []
    for what, x, value in todo:
        label = f"{x.contract.name}, {'pUSD' if what == 'pusd' else 'tokens'}"
        row = {
            "contract": x.contract.address,
            "what": what,
            "from": str(x.pusd if what == "pusd" else int(x.tokens)),
            "to": str(value),
        }
        submitted = False
        try:
            tx = (
                allowance.set_pusd(client, x.contract, value)
                if what == "pusd"
                else allowance.set_tokens(client, x.contract, bool(value))
            )
            submitted = True
            row["transaction"] = str(tx.transaction_hash or tx.transaction_id)
            _record(db, {**row, "state": "sent"})
            tx.wait()
            _record(db, {**row, "state": "done"})
        except Exception as e:  # noqa: BLE001 — each kind is told apart below
            failed = allowance.certainly_failed(e, submitted=submitted)
            _record(
                db, {**row, "state": "failed" if failed else "unknown", "error": str(e)}
            )
            how = "failed" if failed else "outcome not known"
            gas = (
                " This wallet pays gas itself: it needs POL."
                if client._ctx.wallet_type == "EOA"
                else ""
            )
            problems.append(f"{label}: {how} ({type(e).__name__}: {e}).{gas}")
            if stop:
                break
    if problems:
        problems.append("Run `pmbot approve` to see what holds now.")
    return problems


def _record(db: sqlite3.Connection, payload: dict[str, str]) -> None:
    audit(db, "ALLOWANCE", None, payload)
    db.commit()


def _dollars(units: int) -> str:
    return "unlimited" if units >= UNLIMITED // 2 else f"${units / UNIT:,.2f}"


def _result(
    client: Any, now: list[Allowance], note: str = "", exit_code: int = 0
) -> CommandResult:
    balance = int(client.get_balance_allowance(asset_type="COLLATERAL").balance)
    rows = [
        {
            "name": x.contract.name,
            "address": x.contract.address,
            "pusd": None if x.pusd >= UNLIMITED // 2 else x.pusd / UNIT,
            "unlimited": x.pusd >= UNLIMITED // 2,
            "tokens": x.tokens,
        }
        for x in now
    ]
    lines = [
        c.bold("What the exchange may take from your wallet"),
        f"  Wallet {client.wallet} · balance {_dollars(balance)}",
        "",
    ]
    for x in now:
        lines.append(
            f"  {x.contract.name:<20} {x.contract.address}  "
            f"pUSD {_dollars(x.pusd):>12}  tokens {'yes' if x.tokens else 'no'}"
        )
    if any(r["unlimited"] for r in rows):
        lines += ["", c.yellow("`approve --amount` replaces an unlimited allowance.")]
    if note:
        lines += ["", note]
    data = {
        "wallet": str(client.wallet),
        "wallet_type": str(client._ctx.wallet_type),
        "balance": balance / UNIT,
        "contracts": rows,
    }
    return CommandResult(data, "\n".join(lines), exit_code)
