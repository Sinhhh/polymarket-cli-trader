"""Where a scan's markets go: counted by reason, kept with the cycle (0.13.1)."""

from __future__ import annotations

import json
import threading
from pathlib import Path
from typing import Any

import pytest

from conftest import make_market, move_home
from pmbot.cli.parse_args import parse_args
from pmbot.commands import run as run_mod
from pmbot.commands import scan
from pmbot.commands.run import handle_run
from pmbot.db import create_db
from pmbot.utils.bot_config import set_bot_setting
from test_eligibility import Prov, in_play, iso


def market(i: int, **over: Any) -> Any:
    return make_market(
        **{"id": str(i), "slug": f"m{i}", "event_id": f"e{i}", "category": "Tech"}
        | over
    )


MARKETS = [
    market(1),
    market(2, event_id="e1", category="Other"),  # the same event as 1
    market(3),
    market(4),  # over the limit
    market(5, accepting_orders=False),
    market(6, end_date=iso(-1)),
    in_play(id="7", slug="m7"),
    market(8, asks_crypto_price=True),
    market(9, asks_crypto_price=None),
    market(10, best_bid=0.98, best_ask=0.99),
]


@pytest.fixture
def home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    move_home(monkeypatch, tmp_path)
    return tmp_path


@pytest.fixture
def prov(monkeypatch: pytest.MonkeyPatch) -> Prov:
    p = Prov()
    monkeypatch.setattr(scan, "list_top_markets", lambda **_: MARKETS)
    monkeypatch.setattr(scan, "create_research_provider", lambda model=None: p)
    return p


def test_every_market_is_counted_once(home: Path, prov: Prov) -> None:
    db = create_db(":memory:")
    set_bot_setting("research.daily_limit", 2)
    r = scan.run_scan(db, limit=3, min_edge=0.0, min_liquidity=0)
    assert r.funnel == {
        "fetched": 10,
        "not_tradable": 1,
        "other_category": 0,
        "price": 1,
        "timing": 2,
        "crypto_price": 1,
        "untagged": 1,
        "over_limit": 1,
        "eligible": 3,
        "events": 2,
        "fresh_report": 0,
        "over_budget": 1,
    }
    assert r.categories == {"Tech": 2, "Other": 1}
    again = scan.run_scan(db, limit=3, min_edge=0.0, min_liquidity=0).funnel
    assert again["fresh_report"] == 2 and again["over_budget"] == 1


def test_the_cycle_keeps_it_and_the_status_shows_it(
    home: Path, prov: Prov, monkeypatch: pytest.MonkeyPatch
) -> None:
    db = create_db(":memory:")
    monkeypatch.setattr(run_mod, "STEPS", [("scan", run_mod.step_scan)])
    for _ in range(2):
        r = handle_run(parse_args(["run", "--paper"]), db, threading.Event())
        assert r.exit_code == 0
    assert "fetched" not in r.human  # not in the one line per cycle
    kept = json.loads(db.execute("SELECT steps_json FROM runs").fetchone()[0])
    assert kept[0]["detail"]["funnel"]["fetched"] == 10
    s = handle_run(parse_args(["run", "--status"]), db, threading.Event())
    assert "2 scan(s)" in s.human and "10 fetched" in s.human
    assert "Tech" in s.human and "Other" in s.human


def test_a_cycle_of_an_older_version_is_left_out(home: Path) -> None:
    db = create_db(":memory:")
    old = [{"name": "scan", "status": "ok", "seconds": 1, "counts": {"scanned": 9}}]
    db.execute(
        "INSERT INTO runs (started_at, finished_at, status, steps_json)"
        " VALUES (strftime('%s','now'), strftime('%s','now'), 'ok', ?)",
        (json.dumps(old),),
    )
    assert run_mod.scan_week(db) is None
    s = handle_run(parse_args(["run", "--status"]), db, threading.Event())
    assert "fetched" not in s.human


def test_the_status_shows_the_tokens_of_a_run(home: Path) -> None:
    from pmbot.research.roles import record_usage
    from pmbot.research.types import Usage

    db = create_db(":memory:")
    for n in (8_000, 10_000):
        record_usage(db, "m", "single", Usage(1, 2, n, 1_000), 1, "measured")
    record_usage(db, "m", "single", Usage(2, 2), None, "worst_case", "boom")
    s = handle_run(parse_args(["run", "--status"]), db, threading.Event())
    assert "18,000 in" in s.human and "2,000 out" in s.human
    assert "9,000 in / 1,000 out a run" in s.human
