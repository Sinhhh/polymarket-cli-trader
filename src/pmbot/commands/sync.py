"""`pmbot sync` — reconcile the local ledger with the exchange and the wallet."""

from __future__ import annotations

import sqlite3
from dataclasses import asdict

from ..cli.parse_args import ParsedArgs
from ..trading.reconcile import sync_live
from ..utils.env import has_trading_keys
from ..utils.fmt import c
from .types import CommandResult


def handle_sync(a: ParsedArgs, db: sqlite3.Connection, paper: bool) -> CommandResult:
    if paper:
        return CommandResult(
            {"mode": "paper", "orders": []},
            "Paper orders execute (or are cancelled) immediately: nothing to reconcile.",
        )
    if not has_trading_keys():
        return CommandResult(
            {"configured": False},
            "No wallet configured: there is no live account to reconcile.",
        )
    r = sync_live(db)
    lines = [c.bold("Sync — live")]
    for o in r.orders:
        moved = (
            f"{o['from']} → {o['status']}" if o["from"] != o["status"] else o["status"]
        )
        lines.append(
            f"  order #{o['id']} {o['exchange_order_id'] or '(no exchange id)'}: {moved}, "
            f"filled {o['filled_shares']:g}/{o['requested_shares']:g}"
            + (f" — {o['note']}" if o["note"] else "")
        )
    if not r.orders:
        lines.append("  No open or unresolved live orders.")
    lines.append(f"  Fills booked: {r.fills_booked}")
    for i in r.imported:
        lines.append(
            f"  Imported from wallet: {i['shares']:g} {i['side'].upper()} of {i['market']} @ ${i['avg_price']:.3f}"
        )
    if r.resolved:
        lines.append(
            f"  Resolved, awaiting redemption in the wallet (not imported): {len(r.resolved)}"
        )
    for m in r.pending:
        lines.append(c.dim(f"  Pending: {m}"))
    for m in r.mismatches:
        lines.append(c.yellow(f"  Mismatch: {m}"))
    if r.mismatch_assets:
        lines.append(
            c.yellow(
                "  Live buys of a mismatched token are refused until a sync finds "
                "the ledger and the wallet in agreement."
            )
        )
    for e in r.errors:
        lines.append(c.red(f"  Error: {e}"))
    if r.stopped:
        lines.append(c.red(f"  ■ Kill switch ON — {r.stopped}"))
    lines.append(
        c.green("  Ledger matches the exchange.")
        if r.healthy
        else c.yellow("  Not fully reconciled: see above.")
    )
    return CommandResult({**asdict(r), "healthy": r.healthy}, "\n".join(lines))
