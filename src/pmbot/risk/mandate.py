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
from typing import Literal

from ..db.repo import realized_pnl_today
from ..utils.bot_config import bool_setting, num_setting, set_bot_setting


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
    if bool_setting("mandate.kill_switch"):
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
            f"Realized loss today ${-pnl_today:.2f} hit the daily cap of ${max_loss:.2f}",
        )
    return MandateDecision(True, "Within mandate")


def engage_kill_switch() -> None:
    set_bot_setting("mandate.kill_switch", True)


def release_kill_switch() -> None:
    set_bot_setting("mandate.kill_switch", False)


def mandate_status(db: sqlite3.Connection) -> dict[str, float | bool]:
    return {
        "kill_switch": bool_setting("mandate.kill_switch"),
        "max_shares_per_order": num_setting("mandate.max_shares_per_order"),
        "max_notional_per_order": num_setting("mandate.max_notional_per_order"),
        "max_daily_loss": num_setting("mandate.max_daily_loss"),
        "max_total_exposure": num_setting("mandate.max_total_exposure"),
        "realized_pnl_today": round(realized_pnl_today(db, False), 2),
        "paper_realized_pnl_today": round(realized_pnl_today(db, True), 2),
    }
