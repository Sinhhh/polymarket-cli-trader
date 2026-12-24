"""Mandate + kill switch: hard caps enforced at the single order-placement
chokepoint (trading/orders.py), so no command, agent tool or future code path can
place an order that violates them. Sells reduce exposure on Polymarket (there is
no naked shorting — "short" means buying NO), so caps apply to buys.

The kill switch stops NEW exposure: every BUY is refused. Sells stay allowed so
positions can be wound down, and they can only reduce exposure: execute_order()
refuses a sell above the shares held (paper ledger; live wallet, less shares
already offered), and the exchange refuses an oversell in any case. Cancels
(`cancel`, `cancel --all`) never pass through here."""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass
from typing import Any, Literal

from ..db import start_of_utc_day
from ..db.repo import (
    fees_paid_since,
    realized_pnl_today,
    shares_sold_without_basis_since,
)
from ..utils.bot_config import (
    config_problem,
    config_unreadable,
    num_setting,
    set_bot_setting,
    stored_settings,
)


@dataclass
class MandateDecision:
    allowed: bool
    reason: str


def check_mandate(
    db: sqlite3.Connection,
    *,
    action: Literal["buy", "sell"],
    shares: float,
    price: float,
    paper: bool,
) -> MandateDecision:
    """`price` is the worst-case price per share (limit, or the slippage cap on a market order)."""
    if action == "sell":
        return MandateDecision(
            True, "Sells reduce exposure (allowed with the kill switch on)"
        )
    problem = config_problem()
    if problem:
        return MandateDecision(
            False, f"Settings cannot be trusted — new exposure is refused: {problem}"
        )
    if kill_switch_on():
        return MandateDecision(
            False,
            "Kill switch is ON — new exposure is refused (sells and cancels still work). "
            "Run `resume` to re-enable buying.",
        )

    max_shares = num_setting("mandate.max_shares_per_order")
    if shares > max_shares:
        return MandateDecision(
            False, f"Order of {shares:g} shares exceeds mandate cap of {max_shares:g}"
        )

    notional = shares * price
    max_notional = num_setting("mandate.max_notional_per_order")
    if notional > max_notional + 1e-9:
        return MandateDecision(
            False,
            f"Order notional ${notional:.2f} exceeds mandate cap of ${max_notional:.2f}",
        )

    pnl_today = realized_pnl_today(db, paper)
    max_loss = num_setting("mandate.max_daily_loss")
    if pnl_today <= -max_loss:
        return MandateDecision(
            False,
            f"Realized loss today ${-pnl_today:.2f} (net of fees) hit the daily cap of ${max_loss:.2f}",
        )
    return MandateDecision(True, "Within mandate")


def kill_switch_on() -> bool:
    """Only a stored `false`, or no stored value in a readable config.json,
    releases it. Anything else (a typo, a non-boolean, null, a file that cannot
    be read) counts as engaged."""
    if config_unreadable():
        return True
    stored = stored_settings()
    return (
        "mandate.kill_switch" in stored and stored["mandate.kill_switch"] is not False
    )


def engage_kill_switch() -> None:
    set_bot_setting("mandate.kill_switch", True)


def release_kill_switch() -> None:
    set_bot_setting("mandate.kill_switch", False)


def mandate_status(db: sqlite3.Connection) -> dict[str, Any]:
    since = start_of_utc_day()
    return {
        "kill_switch": kill_switch_on(),
        "config_problem": config_problem(),
        "max_shares_per_order": num_setting("mandate.max_shares_per_order"),
        "max_notional_per_order": num_setting("mandate.max_notional_per_order"),
        "max_daily_loss": num_setting("mandate.max_daily_loss"),
        "max_total_exposure": num_setting("mandate.max_total_exposure"),
        "realized_pnl_today": round(realized_pnl_today(db, False), 2),
        # Not in realized_pnl_today: their P&L is unknown (no cost basis).
        "shares_sold_without_basis_today": shares_sold_without_basis_since(db, since),
        "paper_realized_pnl_today": round(realized_pnl_today(db, True), 2),
        # Both realized figures are net of these fees (unknown ones not included).
        "fees_today": fees_paid_since(db, since, False).to_dict(),
        "paper_fees_today": fees_paid_since(db, since, True).to_dict(),
    }
