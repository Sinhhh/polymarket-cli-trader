"""The money properties can fail: each bug, planted in a copy of the source, is
caught by the property named for it. Every property has at least one bug."""

from __future__ import annotations

import ast
import os
import re
import shutil
import subprocess
import sys
from collections.abc import Iterator
from concurrent.futures import Future, ThreadPoolExecutor
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
PROPERTIES = ROOT / "tests" / "test_money_properties.py"
SRC = Path(os.environ.get("PMBOT_VERIFY_SRC", ROOT / "src"))

FEE = "test_a_match_fee_is_the_formula_to_a_thousandth_of_a_cent"
FILL = "test_a_fill_costs_the_sum_of_its_matches_and_an_unknown_fee_is_never_zero"
TOTAL = "test_one_unknown_fee_makes_the_total_unknown"
BUY = "test_a_buy_takes_the_cheapest_shares_within_its_limit"
SELL = "test_a_sell_takes_the_dearest_bids_within_its_limit"
BUDGET = "test_a_buy_never_spends_more_than_its_budget"
NOTIONAL = "test_an_order_within_the_notional_cap_is_the_largest_one"
GROWTH = "test_no_other_size_grows_wealth_faster_than_full_kelly"
LIMITS = "test_a_kelly_size_respects_every_limit"
DEARER = "test_a_dearer_level_is_bought_only_for_its_own_edge"
NO_EDGE = "test_nothing_is_bought_without_an_edge"
LEDGER = "test_cash_and_positions_are_what_the_trades_add_up_to"

# (property, file, code as it is, the bug)
BUGS = [
    (FEE, "trading/fees.py", "(price * (1.0 - price)) ** params.exponent", "price * (1.0 - price)"),
    (FILL, "trading/fees.py", 'return FeeQuote(None, "unknown", {"reason": "no fee schedule", **(extra or {})})', 'return FeeQuote(0.0, "estimated")'),
    (TOTAL, "trading/fees.py", "if len(known) < len(fills):", "if not known:"),
    (BUY, "trading/execution.py", "lv.price > max_price + _EPS", "lv.price >= max_price"),
    (SELL, "trading/execution.py", "key=lambda lv: -lv.price,", "key=lambda lv: lv.price,"),
    (BUDGET, "trading/execution.py", "max((max_cost - cost) / lv.price, 0.0)", "max_cost / lv.price"),
    (NOTIONAL, "trading/execution.py", "min(top, cap / lv.price)", "top"),
    (GROWTH, "trading/execution.py", "w_no, w_yes = bankroll - cost, bankroll - cost + n", "w_no, w_yes = bankroll, bankroll + n"),
    # The size is right, but its fee is left out of what it costs.
    (LIMITS, "risk/kelly.py", "dollars=round(est.gross_cost + fee_total, 2)", "dollars=round(est.gross_cost, 2)"),
    # Dearer levels are bought although their own edge is gone.
    (DEARER, "risk/kelly.py", "if net.price <= worst + 1e-9]", "if raw.price <= worst + 1e-9]"),
    (LIMITS, "risk/kelly.py", "target = n_full * multiplier * liquidity_haircut", "target = n_full * liquidity_haircut"),
    (NO_EDGE, "risk/kelly.py", "    if top_edge < min_edge:", "    if top_edge < min_edge - 0.05:"),
    (LEDGER, "trading/bankroll.py", "+ realized_open - fees - exposure", "- fees - exposure"),
    (LEDGER, "db/repo.py", 'pnl = sold * (price - pos["avg_price"])', 'pnl = shares * price - pos["avg_price"]'),
]  # fmt: skip


def _run(folder: Path, name: str, rel: str, good: str, bad: str) -> tuple[int, str]:
    src = folder / "src"
    shutil.copytree(SRC, src, ignore=shutil.ignore_patterns("__pycache__"))
    code = (src / "pmbot" / rel).read_text("utf-8")
    assert code.count(good) == 1, f"{rel} changed: plant this bug somewhere else"
    (src / "pmbot" / rel).write_text(code.replace(good, bad), "utf-8")
    p = subprocess.run(
        [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", "-o", f"pythonpath={src}", f"{PROPERTIES}::{name}"],
        capture_output=True, text=True, cwd=ROOT, timeout=300, env={**os.environ, "PYTHONPATH": str(src), "HYPOTHESIS_STORAGE_DIRECTORY": str(folder / "hypothesis")},
    )  # fmt: skip
    return p.returncode, p.stdout + p.stderr


@pytest.fixture(scope="module")
def runs(
    tmp_path_factory: pytest.TempPathFactory,
) -> Iterator[dict[tuple[str, str, str, str], Future[tuple[int, str]]]]:
    with ThreadPoolExecutor(max_workers=os.cpu_count() or 2) as pool:
        yield {
            bug: pool.submit(_run, tmp_path_factory.mktemp("bug"), *bug) for bug in BUGS
        }


@pytest.mark.parametrize("bug", BUGS, ids=lambda b: f"{b[1]}: {b[3]}")
def test_the_property_catches_its_bug(
    bug: tuple[str, str, str, str],
    runs: dict[tuple[str, str, str, str], Future[tuple[int, str]]],
) -> None:
    code, out = runs[bug].result()
    # Hypothesis found the input: the test did not just fail to start.
    assert code == 1 and re.search("Falsifying example|Failing test case", out), out


def test_every_property_has_a_planted_bug() -> None:
    names = {
        n.name
        for n in ast.parse(PROPERTIES.read_text("utf-8")).body
        if isinstance(n, ast.FunctionDef) and n.name.startswith("test_")
    }
    assert names == {b[0] for b in BUGS}
