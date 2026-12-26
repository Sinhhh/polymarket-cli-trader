"""Row 8: Nautilus fees against pmbot's.   python check_fees.py DIR   (venv B)

Reads what check_nautilus.py wrote."""

from __future__ import annotations

import json
import sys
from collections.abc import Callable
from pathlib import Path
from typing import Any

PRICES = (0.05, 0.37, 0.50, 0.95)
LIMIT = 0.00001


def problems(
    row: dict[str, Any],
    params: tuple[float, float, bool],
    fee: Callable[[float, float], float],
) -> list[str]:
    if not row["loaded"]:
        return ["Nautilus did not load the market"]
    s = row["schedule"] or {}
    theirs = (
        float(s.get("rate", 0)),
        float(s.get("exponent", 1)),
        bool(s.get("takerOnly", True)),
    )
    out = [] if theirs == params else [f"schedule {theirs} against {params}"]
    if [p for p, _ in row["fees"]] != list(PRICES):
        out.append(f"filled at {[p for p, _ in row['fees']]}")
    for price, paid in row["fees"]:
        ours = fee(price, row["shares"])
        if abs(paid - ours) > LIMIT + 1e-9:
            out.append(f"at {price}: {paid} against {ours}")
    return out


def main(folder: Path) -> None:
    import common

    common.check_environment(needs_home=True)
    from pmbot.polymarket.public import fetch_markets_by_ids
    from pmbot.trading.fees import match_fee

    common.check_environment(needs_home=True)
    rows = json.loads((folder / "nautilus_fees.json").read_text())
    found = fetch_markets_by_ids([r["id"] for r in rows], closed=None)
    bad = 0
    for r in rows:
        m = found.markets.get(r["id"])
        if m is None or m.fee is None:
            out = ["pmbot has no fee schedule for it"]
        else:
            f = m.fee

            def fee(price: float, shares: float, f: Any = f) -> float:
                return match_fee(f, shares=shares, price=price, role="taker")

            free = f.rate == 0 and not r["schedule"]
            mine = (0.0, 1.0, True) if free else (f.rate, f.exponent, f.taker_only)
            out = problems(r, mine, fee)
        bad += bool(out)
        print(f"{'FAIL' if out else 'ok':<5}{r['slug'][:60]:<62}{'; '.join(out)}")
    print(f"8 fees: {'FAIL' if bad else 'pass'}: {len(rows) - bad} of {len(rows)}")


if __name__ == "__main__":
    main(Path(sys.argv[1]))
