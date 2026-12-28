"""May this account open positions (roadmap v0.12 §6)? Two answers of the exchange,
read before every live BUY: is the account in closed-only mode, and is trading
blocked where this machine is. Passing is not permission: the second one sees the
machine's address, not the person. What cannot be read counts as no."""

from __future__ import annotations

from typing import Any

import httpx

from .trading import secure_client

GEOBLOCK_URL = "https://polymarket.com/api/geoblock"
TIMEOUT = 5.0


def trading_problem(client: Any = None) -> str | None:
    """Why nothing may be bought live now, or None. Errors are named by kind."""
    try:
        closed_only = (client or secure_client()).get_closed_only_mode()
    except Exception as e:  # noqa: BLE001 — unknown is a refusal
        return f"the account's closed-only mode cannot be read ({type(e).__name__})"
    if closed_only is not False:
        return "Polymarket has put this account in closed-only mode"
    try:
        r = httpx.get(GEOBLOCK_URL, timeout=TIMEOUT)
        blocked = r.json().get("blocked") if r.status_code == 200 else None
    except Exception as e:  # noqa: BLE001
        return f"Polymarket's location check cannot be read ({type(e).__name__})"
    if blocked is True:
        return "Polymarket does not allow trading from this location"
    if blocked is not False:
        return f"Polymarket's location check cannot be read (HTTP {r.status_code})"
    return None
