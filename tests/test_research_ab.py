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


# --- the paired evaluation (backtest --mode ab) --------------------------------

from pmbot.eval import ab as ab_eval  # noqa: E402
from pmbot.eval import clusters  # noqa: E402
from pmbot.research.role_policy import POLICY, PolicyEntry  # noqa: E402


def resolve(db: Any, mid: str, yes: bool) -> None:
    import time

    store.record_event(
        db,
        store.RESOLUTION,
        mid,
        {
            "yes_won": yes,
            "closed_ts": int(time.time()) + 3600,
            "observed_at": int(time.time()) + 3600,
        },
    )


def pair(
    db: Any, mid: str, p_single: float, p_roles: float, yes: bool | None, **prov: Any
) -> None:
    """One sampled market: the single report at p_single, the roles shadow at p_roles."""

    class Two(RolesProv):
        n = 0

        def research(self, subject: Any) -> Any:
            self.n += 1
            p = p_single if self.n == 1 else p_roles
            self.out = output(
                probability_yes=p,
                probability_low=max(0.01, p - 0.05),
                probability_high=min(0.99, p + 0.05),
            ).model_copy(
                update={
                    "usage": {
                        "llm_calls": 1,
                        "web_searches": 2,
                        "input_tokens": 10,
                        "output_tokens": 5,
                    }
                }
            )
            return super().research(subject)

    research(
        db,
        Two(**prov),
        market=make_market(
            id=mid,
            event_id=f"e{mid}",
            slug=f"m{mid}",
            category="Politics" if int(mid) % 2 else "Sports",
        ),
    )
    if yes is not None:
        resolve(db, mid, yes)


def test_no_pairs_says_how_to_start() -> None:
    ev = ab_eval.evaluate_ab(create_db(":memory:"), days=30)
    assert ev.sampled_pairs == 0 and "research.ab_fraction" in ev.warnings[0]


def test_paired_differences_roles_minus_single(
    always: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(clusters, "MIN_EVENTS", 2)
    db = create_db(":memory:")
    pair(db, "1", 0.6, 0.8, True)  # roles closer: (0.04 - 0.16) = -0.12
    pair(db, "2", 0.6, 0.4, False)  # roles closer: (0.16 - 0.36) = -0.20
    pair(db, "3", 0.5, 0.5, None)  # unresolved
    ev = ab_eval.evaluate_ab(db, days=30)
    assert ev.sampled_pairs == 3 and ev.scored_pairs == 2 and ev.unresolved == 1
    assert ev.brier.mean == pytest.approx(-0.16)
    assert ev.brier.ci is not None and ev.brier.ci[1] < 0
    assert ev.log_loss.mean is not None and ev.log_loss.mean < 0
    assert (ev.yes, ev.no) == (1, 1)
    assert ev.arms["single"].coverage == 1 and ev.arms["roles"].coverage == 1
    assert ev.arms["roles"].llm_calls == 3 and ev.arms["single"].llm_calls == 1
    assert {g.dimension for g in ev.breakdowns} == {"category", "resolution complexity"}
    assert all(g.low_n for g in ev.breakdowns)
    assert ev.noise_floor and any("noise floor" in w for w in ev.warnings)
    assert any("too few" in w for w in ev.warnings)
    assert any("does not decide" in w for w in ev.warnings)


def test_a_split_market_is_counted_apart(always: None) -> None:
    db = create_db(":memory:")
    pair(db, "1", 0.6, 0.8, None)
    store.record_event(
        db,
        store.RESOLUTION,
        "1",
        {"outcome": "SPLIT", "yes_won": None, "payout_yes": 0.5},
    )
    ev = ab_eval.evaluate_ab(db, days=30)
    assert (ev.split, ev.scored_pairs, ev.unresolved, ev.not_point_in_time) == (
        1,
        0,
        0,
        0,
    )


def test_an_incomplete_arm_counts_against_coverage(always: None) -> None:
    db = create_db(":memory:")
    pair(db, "1", 0.6, 0.8, True, fail=("adversarial",))
    ev = ab_eval.evaluate_ab(db, days=30)
    assert ev.missing_arm == 1 and ev.scored_pairs == 0
    assert ev.arms["roles"].coverage == 0 and ev.arms["single"].coverage == 1


def test_pairs_under_other_hashes_are_not_pooled(
    always: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    db = create_db(":memory:")
    pair(db, "1", 0.6, 0.8, True)
    monkeypatch.setitem(
        POLICY, next(iter(POLICY)), PolicyEntry("no_ai_size")
    )  # the policy changed since
    ev = ab_eval.evaluate_ab(db, days=30)
    assert ev.scored_pairs == 0 and sum(ev.other_hashes.values()) == 1
    assert not ev.noise_floor


def test_complexity_comes_from_the_resolution_flags(always: None) -> None:
    db = create_db(":memory:")
    pair(db, "1", 0.6, 0.8, True)  # one high flag (FLAG)
    pair(db, "2", 0.6, 0.8, True, resolution={"flags": [], "summary": ""})
    ev = ab_eval.evaluate_ab(db, days=30)
    keys = {g.key: g.n for g in ev.breakdowns if g.dimension == "resolution complexity"}
    assert keys == {"0": 1, "1": 1}


def test_backtest_mode_ab_renders_and_exports(always: None, tmp_path: Any) -> None:
    import csv

    from pmbot.cli.parse_args import parse_args
    from pmbot.commands import misc

    db = create_db(":memory:")
    pair(db, "1", 0.6, 0.8, True)
    pair(db, "2", 0.6, 0.4, False)
    out = tmp_path / "ab.csv"
    res = misc.handle_ab_backtest(
        parse_args(["backtest", "--mode", "ab", "--export", str(out)]), db
    )
    assert "roles − single" in res.human and "Coverage and cost" in res.human
    rows = list(csv.DictReader(out.read_text().splitlines()))
    assert [r["status"] for r in rows] == ["scored", "scored"] and rows[0][
        "p_roles"
    ] == "0.8"


def test_backtest_mode_ab_hides_the_difference_until_a_pair_is_scored(
    always: None,
) -> None:
    from pmbot.cli.parse_args import parse_args
    from pmbot.commands import misc

    db = create_db(":memory:")
    pair(db, "1", 0.6, 0.8, None)  # sampled, not resolved
    res = misc.handle_ab_backtest(parse_args(["backtest", "--mode", "ab"]), db)
    assert "Paired difference" not in res.human and "No scored pair yet" in res.human
    assert "Coverage and cost" in res.human


# --- fixed reads (backtest --mode ab --record; roadmap §9.7) -------------------


def run_ab(db: Any, *args: str) -> Any:
    from pmbot.cli.parse_args import parse_args
    from pmbot.commands import misc

    return misc.handle_ab_backtest(parse_args(["backtest", "--mode", "ab", *args]), db)


def test_an_unrecorded_run_is_an_interim_look(always: None) -> None:
    db = create_db(":memory:")
    pair(db, "1", 0.6, 0.8, True)
    res = run_ab(db)
    assert db.execute("SELECT COUNT(*) FROM ab_reads").fetchone()[0] == 0
    assert "None yet" in res.human and any("interim" in w for w in res.data.warnings)


def test_record_keeps_one_read_per_interval(
    always: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(clusters, "MIN_EVENTS", 2)
    db = create_db(":memory:")
    pair(db, "1", 0.6, 0.8, True)
    pair(db, "2", 0.6, 0.4, False)
    first = run_ab(db, "--record")
    assert first.data.recorded is not None and "Recorded this read" in first.human
    assert first.data.recorded.scored_pairs == 2 and first.data.recorded.favours_roles

    db.execute("UPDATE ab_reads SET created_at = created_at - 10 * 86400")
    second = run_ab(db, "--record")  # 10 days after the last read: not due (30)
    assert second.data.recorded is None and "Not recorded" in second.data.warnings[0]
    assert db.execute("SELECT COUNT(*) FROM ab_reads").fetchone()[0] == 1
    assert any("single read does not count" in w for w in second.data.warnings)

    db.execute("UPDATE ab_reads SET created_at = created_at - 21 * 86400")
    third = run_ab(db, "--record")
    assert third.data.recorded is not None and len(third.data.reads) == 2
    assert "2 of 2 read(s) crossed" in third.human and "same" in third.human
    assert not any("single read does not count" in w for w in third.data.warnings)


def test_reads_under_other_hashes_are_not_shown_but_keep_the_schedule(
    always: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    db = create_db(":memory:")
    pair(db, "1", 0.6, 0.8, True)
    assert run_ab(db, "--record").data.recorded is not None
    monkeypatch.setitem(POLICY, next(iter(POLICY)), PolicyEntry("no_ai_size"))
    res = run_ab(db, "--record")
    assert res.data.reads == [] and res.data.recorded is None  # schedule still holds
    assert "Not recorded" in res.data.warnings[0]


def test_mixed_direction_is_flagged() -> None:
    reads = [
        ab_eval.AbRead(1, 0, 180, 30, -0.01, (-0.02, 0.0), None, None),
        ab_eval.AbRead(2, 1, 180, 40, 0.01, (-0.01, 0.02), None, None),
    ]
    s = ab_eval.reads_summary(reads)
    assert s["consistent_direction"] is False and s["crossed"] == 0


def test_no_read_is_recorded_without_a_scored_pair(always: None) -> None:
    db = create_db(":memory:")
    pair(db, "1", 0.6, 0.8, None)
    res = run_ab(db, "--record")
    assert (
        res.data.recorded is None
        and res.data.warnings[0] == "Not recorded: no scored pair yet."
    )
    assert db.execute("SELECT COUNT(*) FROM ab_reads").fetchone()[0] == 0
