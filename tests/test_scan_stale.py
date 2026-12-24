"""A stale cached report (expired, or the market moved since) is shown in a
scan for reference but never raises an alert or records a signal: with
--dry-run and when the research budget is spent, no fresh research replaces it."""

from __future__ import annotations

from typing import Any

import pytest

from conftest import make_market
from pmbot.commands import scan
from pmbot.db import create_db
from pmbot.polymarket.types import PmOutcome
from pmbot.utils.bot_config import set_bot_setting
from test_history import Prov, output


def market(p: float) -> Any:
    return make_market(
        yes=PmOutcome("Yes", "yes-asset", p),
        no=PmOutcome("No", "no-asset", round(1 - p, 4)),
        best_bid=round(p - 0.01, 4),
        best_ask=round(p + 0.01, 4),
        last_trade_price=p,
    )


@pytest.fixture
def env(monkeypatch: pytest.MonkeyPatch) -> Any:
    state: dict[str, Any] = {"markets": [market(0.50)]}
    prov = Prov(output(probability_yes=0.75, probability_low=0.7, probability_high=0.8))
    monkeypatch.setattr(scan, "list_top_markets", lambda **_: state["markets"])
    monkeypatch.setattr(scan, "create_research_provider", lambda model=None: prov)
    state["db"], state["prov"] = create_db(":memory:"), prov
    return state


def run(env: Any, **kw: Any) -> Any:
    return scan.run_scan(env["db"], limit=5, min_edge=0.0, min_liquidity=0, **kw)


def alerts(env: Any) -> int:
    return int(env["db"].execute("SELECT COUNT(*) FROM alerts").fetchone()[0])


def test_a_fresh_report_alerts(env: Any) -> None:
    r = run(env)
    assert r.rows[0].stale is None and alerts(env) == 1


def test_dry_run_marks_a_moved_market_stale_and_does_not_alert(env: Any) -> None:
    run(env)
    env["markets"] = [market(0.58)]  # moved 8pp since the research (limit 5pp)
    r = run(env, cache_only=True)
    assert env["prov"].calls == 1  # no new research in a dry run
    (row,) = r.rows
    assert row.stale and "moved" in row.stale
    assert alerts(env) == 1  # only the first, fresh one
    text = scan.render_scan(r)
    assert "stale" in text and "no alert" in text


def test_a_spent_budget_marks_the_old_report_stale(env: Any) -> None:
    run(env)
    set_bot_setting("research.daily_limit", 1)
    env["markets"] = [market(0.58)]
    r = run(env)
    assert r.budget_exhausted and env["prov"].calls == 1
    assert r.rows[0].stale and alerts(env) == 1


def test_a_stale_report_is_not_recorded_as_an_edge_observation(env: Any) -> None:
    run(env)
    n = env["db"].execute("SELECT COUNT(*) FROM edge_history").fetchone()[0]
    env["markets"] = [market(0.58)]
    run(env, cache_only=True)
    assert env["db"].execute("SELECT COUNT(*) FROM edge_history").fetchone()[0] == n
