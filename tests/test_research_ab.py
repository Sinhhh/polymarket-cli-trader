"""Paired A/B research (roadmap v0.9 §8, 0.9.1): with research.ab_fraction > 0
a random sample of research runs is also run in the other mode as a shadow,
which is evaluated but never cached, sized, alerted on or counted toward
research.daily_limit, and only started when it fits the caps."""

from __future__ import annotations

from typing import Any

import pytest

from conftest import make_market
from pmbot.commands import scan
from pmbot.db import create_db
from pmbot.history import store
from pmbot.polymarket.types import PmOutcome
from pmbot.research import ab, latest_report, research_runs_today
from pmbot.research.roles import usage_today
from pmbot.utils.bot_config import set_bot_setting
from test_history import output
from test_research_roles import RolesProv, research


@pytest.fixture
def always(monkeypatch: pytest.MonkeyPatch) -> None:
    """Every draw samples (the fraction still has to be > 0)."""
    monkeypatch.setattr(ab, "_random", lambda: 0.0)
    set_bot_setting("research.ab_fraction", 0.5)


def rows(db: Any) -> list[dict[str, Any]]:
    return [
        dict(r)
        for r in db.execute(
            "SELECT id, research_mode, shadow, ab_pair FROM research_reports ORDER BY id"
        )
    ]


def test_off_by_default_no_shadow() -> None:
    db = create_db(":memory:")
    research(db, RolesProv())
    assert [(r["shadow"], r["ab_pair"]) for r in rows(db)] == [(0, None)]


def test_a_draw_above_the_fraction_samples_nothing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(ab, "_random", lambda: 0.7)
    set_bot_setting("research.ab_fraction", 0.5)
    db = create_db(":memory:")
    research(db, RolesProv())
    assert len(rows(db)) == 1


def test_a_sampled_run_stores_a_shadow_in_the_other_mode(always: None) -> None:
    db, p = create_db(":memory:"), RolesProv()
    r = research(db, p)
    assert r.research_mode == "single"  # the caller gets the active-mode report
    rs = rows(db)
    assert [(x["research_mode"], x["shadow"], x["ab_pair"]) for x in rs] == [
        ("single", 0, rs[0]["id"]),
        ("roles", 1, rs[0]["id"]),
    ]
    assert p.calls == 2  # the researcher ran once per mode


def test_the_shadow_is_never_cached_and_not_counted_as_a_market(always: None) -> None:
    db = create_db(":memory:")
    research(db, RolesProv())
    set_bot_setting("research.mode", "roles")
    assert (
        latest_report(db, make_market().id) is None
    )  # the roles shadow does not stand in
    assert research_runs_today(db) == 1
    # ...but its calls count: single (1) + roles shadow (3)
    assert usage_today(db).llm_calls == 4


def test_roles_mode_shadows_single(always: None) -> None:
    set_bot_setting("research.mode", "roles")
    db = create_db(":memory:")
    research(db, RolesProv())
    assert [(x["research_mode"], x["shadow"]) for x in rows(db)] == [
        ("roles", 0),
        ("single", 1),
    ]


def test_a_failed_shadow_keeps_the_pair_with_a_missing_arm(always: None) -> None:
    class ShadowFails(RolesProv):
        def call_json(self, *a: Any, **k: Any) -> Any:
            raise RuntimeError("down")

    db = create_db(":memory:")
    research(
        db, ShadowFails(fail=())
    )  # roles shadow: both roles fail → incomplete, still stored
    rs = rows(db)
    assert (
        len(rs) == 2 and rs[1]["shadow"] == 1
    )  # an incomplete roles shadow is a stored arm

    class ResearcherFailsSecond(RolesProv):
        n = 0

        def research(self, subject: Any) -> Any:
            self.n += 1
            if self.n == 2:
                raise RuntimeError("shadow researcher down")
            return super().research(subject)

    db2 = create_db(":memory:")
    research(db2, ResearcherFailsSecond())
    rs2 = rows(db2)
    assert (
        len(rs2) == 1 and rs2[0]["ab_pair"] == rs2[0]["id"]
    )  # sampled, one arm missing
    charged = [
        r[0] for r in db2.execute("SELECT charged FROM research_usage ORDER BY id")
    ]
    assert charged == ["measured", "worst_case"]


def test_no_shadow_when_it_would_not_fit_the_caps(always: None) -> None:
    set_bot_setting("research.max_llm_calls_per_day", 3)  # single 1 + roles 3 = 4
    db = create_db(":memory:")
    research(db, RolesProv())
    assert [(x["shadow"], x["ab_pair"]) for x in rows(db)] == [(0, None)]


def test_the_shadow_forecast_event_is_marked(always: None) -> None:
    db = create_db(":memory:")
    research(db, RolesProv())
    evs = [e["payload"] for e in store.events(db, store.FORECAST)]
    assert [e.get("shadow", False) for e in evs] == [False, True]
    assert evs[1]["ab_pair"] == evs[0]["report_id"]
    assert evs[0]["research_mode"] == "single" and evs[1]["research_mode"] == "roles"


def test_scan_samples_and_never_alerts_on_a_shadow(
    always: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    markets = [
        make_market(
            id=str(i),
            slug=f"m{i}",
            yes=PmOutcome("Yes", f"y{i}", 0.5),
            no=PmOutcome("No", f"n{i}", 0.5),
            best_bid=0.49,
            best_ask=0.51,
            last_trade_price=0.5,
        )
        for i in range(2)
    ]
    prov = RolesProv(
        output(probability_yes=0.75, probability_low=0.7, probability_high=0.8)
    )
    monkeypatch.setattr(scan, "list_top_markets", lambda **_: markets)
    monkeypatch.setattr(scan, "create_research_provider", lambda model=None: prov)
    db = create_db(":memory:")
    r = scan.run_scan(db, limit=5, min_edge=0.0, min_liquidity=0)
    assert r.researched == 2
    assert sorted(x["shadow"] for x in rows(db)) == [0, 0, 1, 1]
    assert (
        db.execute("SELECT COUNT(*) FROM alerts").fetchone()[0] == 2
    )  # one per market, not per report


def test_scan_starts_only_the_shadows_that_fit(
    always: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    markets = [make_market(id=str(i), slug=f"m{i}") for i in range(2)]
    prov = RolesProv()
    monkeypatch.setattr(scan, "list_top_markets", lambda **_: markets)
    monkeypatch.setattr(scan, "create_research_provider", lambda model=None: prov)
    set_bot_setting(
        "research.max_llm_calls_per_day", 5
    )  # 2 single runs (2) + one roles shadow (3)
    db = create_db(":memory:")
    scan.run_scan(db, limit=5, min_edge=0.0, min_liquidity=0)
    assert sorted(x["shadow"] for x in rows(db)) == [0, 0, 1]


def test_the_fraction_is_a_fraction() -> None:
    from pmbot.utils.bot_config import coerce_setting

    assert coerce_setting("research.ab_fraction", "1") == 1
    with pytest.raises(ValueError, match="research.ab_fraction"):
        coerce_setting("research.ab_fraction", "1.5")


def test_shadows_stay_out_of_the_forecast_eval_and_memory(always: None) -> None:
    from pmbot.eval.forecast import evaluate_forecasts, load_forecasts

    db = create_db(":memory:")
    research(db, RolesProv())
    assert (
        len(load_forecasts(db)) == 1
        and len(load_forecasts(db, include_shadows=True)) == 2
    )
    ev = evaluate_forecasts(db, days=30)
    assert ev.overview.total_forecasts == 1 and not any(
        "other mode" in w for w in ev.warnings
    )
