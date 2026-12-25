"""Mandate + kill switch: hard caps enforced at the single order-placement
chokepoint (trading/orders.py), so no command, agent tool or future code path can
place an order that violates them. Sells reduce exposure on Polymarket (there is
no naked shorting — "short" means buying NO), so caps apply to buys.

The kill switch stops NEW exposure: every BUY is refused. Sells stay allowed so
positions can be wound down, and they can only reduce exposure: execute_order()
refuses a sell above the shares held (paper ledger; live wallet, less shares
already offered), and the exchange refuses an oversell in any case. Cancels
(`cancel`, `cancel --all`) never pass through here.

The switch is a file, KILL, that no settings write can touch."""

from __future__ import annotations

import json
import os
import sqlite3
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

from ..db import now_sec, start_of_utc_day
from ..db.repo import (
    fees_paid_since,
    realized_pnl_today,
    shares_sold_without_basis_since,
)
from ..utils.bot_config import (
    config_problem,
    config_unreadable,
    num_setting,
    store_kill_setting,
    stored_settings,
)
from ..utils.locks import LockTimeoutError, order_lock
from ..utils.paths import app_path, sync_dir, write_atomic

KILL_LOCK_WAIT = 15.0  # seconds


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


def _kill_file() -> Path:
    return app_path("KILL")


def _kill_file_there() -> bool:
    """Only a file that is certainly absent counts as absent."""
    try:
        os.lstat(_kill_file())
    except FileNotFoundError:
        return False
    except OSError:
        return True
    return True


def kill_switch_on() -> bool:
    """On if the KILL file exists, or the older `mandate.kill_switch` setting is
    stored as anything but `false`, or either cannot be read."""
    if _kill_file_there() or config_unreadable():
        return True
    stored = stored_settings()
    return (
        "mandate.kill_switch" in stored and stored["mandate.kill_switch"] is not False
    )


def write_kill_file(reason: str | None = None) -> None:
    """The switch is on from here: every BUY that has not yet read it is refused."""
    write_atomic(_kill_file(), json.dumps({"at": now_sec(), "reason": reason}))


def engage_kill_switch(
    reason: str | None = None, *, wait: float = KILL_LOCK_WAIT
) -> bool:
    """Turn it on, then wait for a BUY that was already past its check. True when
    confirmed: no BUY commits or is submitted after this returns. False: the
    switch is on, but that one BUY may still complete (roadmap v0.11.1 §4.2)."""
    write_kill_file(reason)
    try:
        with order_lock(wait):
            if not _kill_file_there():  # a resume got in between
                write_kill_file(reason)
    except LockTimeoutError:
        return False
    return True


def release_kill_switch(*, wait: float = KILL_LOCK_WAIT) -> None:
    """Under the same lock as `kill` and BUYs, so they have one order. The file
    goes last: if anything fails before, the switch stays on."""
    with order_lock(wait):
        if stored_settings().get("mandate.kill_switch", False) is not False or (
            config_unreadable()
        ):
            store_kill_setting(False)
        _kill_file().unlink(missing_ok=True)
        sync_dir(_kill_file().parent)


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
