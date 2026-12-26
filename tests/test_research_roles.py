"""Multi-role research (roadmap v0.9, 0.9.0): behind research.mode=roles, the
researcher stays the only source of probability, the resolution analyst and the
adversarial reviewer return flags and counter-evidence only, a Python policy
table (all display_only) decides what they change, an incomplete report fails
closed for AI orders, the cache never crosses modes, and the budget caps refuse
a run before it starts."""

from __future__ import annotations

import inspect
import json
import re
from pathlib import Path
from typing import Any

import pytest

from conftest import make_market, move_home
from pmbot.commands import scan
from pmbot.db import create_db
from pmbot.history import store
from pmbot.history.versions import role_hashes, role_prompt_hash
from pmbot.polymarket.types import PmOutcome
from pmbot.research import (
    ResearchBudgetExceededError,
    get_research,
    latest_report,
    research_runs_today,
    role_policy,
    role_prompts,
)
from pmbot.research.role_policy import POLICY, PolicyEntry, policy_hash, sizing_effects
from pmbot.research.roles import run_research, usage_today, worst_case
from pmbot.research.types import (
    AdversarialReview,
    CounterItem,
    EvidenceItem,
    JsonCall,
    ResearchOutput,
    ResolutionFlag,
    ResolutionReview,
    Usage,
)
from pmbot.risk.kelly import kelly_multiplier_for
from pmbot.trading.orders import OrderRejectedError, execute_order
from pmbot.utils.bot_config import (
    coerce_setting,
    config_problem,
    reset_bot_config_cache,
    set_bot_setting,
)
from pmbot.utils.paths import app_path
from test_history import Prov, analyze, output
from test_paper_depth import req

FLAG = {
    "kind": "question_mismatch",
    "severity": "high",
    "detail": "resolves on the announcement",
    "quote": "per the official site",
}
ITEM = {
    "kind": "counter_evidence",
    "strength": "strong",
    "detail": "poll moved",
    "source_url": "https://news.example/poll",
}


class RolesProv(Prov):
    """A provider that also answers the two extra roles."""

    def __init__(
        self,
        out: ResearchOutput | None = None,
        resolution: dict[str, Any] | None = None,
        adversarial: dict[str, Any] | None = None,
        fail: tuple[str, ...] = (),
        results: tuple[str, ...] = ("https://news.example/poll",),
    ) -> None:
        super().__init__(
            (out or output()).model_copy(
                update={"usage": Usage(1, 3, 100, 50).to_dict()}
            )
        )
        self.resolution = (
            resolution if resolution is not None else {"flags": [FLAG], "summary": "s"}
        )
        self.adversarial = (
            adversarial
            if adversarial is not None
            else {"items": [ITEM], "summary": "s"}
        )
        self.fail, self.results = fail, list(results)
        self.prompts: dict[str, str] = {}
        self.role_calls = 0

    def research(self, subject: Any) -> ResearchOutput:
        if "researcher" in self.fail:
            raise RuntimeError("researcher down")
        return super().research(subject)

    def worst_case(self, max_searches: int) -> Usage:
        return Usage(llm_calls=1, web_searches=max_searches)

    def research_worst_case(self) -> Usage:
        return Usage(llm_calls=1, web_searches=2)

    def call_json(
        self,
        system: str,
        user: str,
        schema: Any,
        *,
        search_queries: Any = None,
        slugs: Any = (),
        max_searches: int = 0,
    ) -> JsonCall:
        self.role_calls += 1
        role = (
            "resolution"
            if system == role_prompts.RESOLUTION_SYSTEM_PROMPT
            else "adversarial"
        )
        self.prompts[role] = system + "\n" + user
        if role in self.fail:
            raise RuntimeError(f"{role} down")
        body = self.resolution if role == "resolution" else self.adversarial
        return JsonCall(
            json.dumps(body),
            [EvidenceItem(url=u) for u in self.results] if max_searches else [],
            Usage(1, max_searches and 2, 10, 5),
            "fake-served",
        )


@pytest.fixture
def home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    move_home(monkeypatch, tmp_path)
    return tmp_path


@pytest.fixture
def roles_on() -> None:
    set_bot_setting("research.mode", "roles")


def research(db: Any, prov: Prov, **kw: Any) -> Any:
    return get_research(
        db, kw.pop("market", make_market()), provider=prov, market_prob=0.5, **kw
    )


# --- the mode -------------------------------------------------------------


def test_single_is_the_default_and_runs_no_role() -> None:
    db, p = create_db(":memory:"), RolesProv()
    r = research(db, p)
    assert r.research_mode == "single" and r.roles is None and p.role_calls == 0


def test_roles_keeps_the_researchers_probability_and_records_the_roles(
    roles_on: None,
) -> None:
    db, p = create_db(":memory:"), RolesProv(
        output(probability_yes=0.62, probability_low=0.55, probability_high=0.7)
    )
    r = research(db, p)
    assert r.research_mode == "roles" and r.probability_yes == 0.62
    assert r.roles is not None and r.roles.complete
    assert (
        r.roles.resolution and r.roles.resolution.flags[0].kind == "question_mismatch"
    )
    assert r.roles.adversarial and r.roles.adversarial.items[0].url_in_results is True
    assert [x.role for x in r.roles.runs] == ["researcher", "resolution", "adversarial"]
    # usage of the three calls, summed
    assert r.usage == {
        "llm_calls": 3,
        "web_searches": 5,
        "input_tokens": 120,
        "output_tokens": 60,
    }


def test_the_roles_report_survives_the_cache(roles_on: None) -> None:
    db = create_db(":memory:")
    research(db, RolesProv())
    r = latest_report(db, make_market().id)
    assert r is not None and r.from_cache and r.roles is not None
    assert r.roles.resolution and r.roles.resolution.flags[0].severity == "high"


def test_no_role_but_the_researcher_has_a_probability() -> None:
    for m in (ResolutionFlag, ResolutionReview, CounterItem, AdversarialReview):
        assert not any("prob" in f for f in m.model_fields), m
    for schema in (
        role_prompts.RESOLUTION_JSON_SCHEMA,
        role_prompts.ADVERSARIAL_JSON_SCHEMA,
    ):
        assert "prob" not in json.dumps(schema)


def test_a_probability_a_role_adds_is_dropped(roles_on: None) -> None:
    p = RolesProv(
        resolution={
            "flags": [{**FLAG, "probability": 0.1}],
            "probability_yes": 0.1,
            "summary": "",
        },
        adversarial={
            "items": [
                {
                    **ITEM,
                    "probability": 0.2,
                    "source_verified": True,
                    "url_in_results": True,
                    "source_origin": "reviewer_search",
                }
            ],
            "probability_yes": 0.2,
            "summary": "",
        },
        results=(),
    )
    r = research(create_db(":memory:"), p)
    assert r.probability_yes == 0.6
    assert r.roles is not None and "prob" not in json.dumps(r.roles.model_dump())
    # pmbot sets url_in_results itself: the reviewer's own claim is ignored
    assert r.roles.adversarial and r.roles.adversarial.items[0].url_in_results is False
    assert r.roles.adversarial.items[0].source_origin == "not_found"


@pytest.mark.parametrize(
    ("results", "forecaster_found", "origin"),
    [
        (("https://news.example/poll",), False, "reviewer_search"),
        (
            (),
            True,
            "forecaster_source",
        ),  # the forecaster cited it and its search returned it
        ((), False, "not_found"),  # cited by the forecaster, but in no search
    ],
)
def test_where_a_counter_source_came_from(
    roles_on: None, results: Any, forecaster_found: bool, origin: str
) -> None:
    src = [{"title": "Poll", "url": "https://www.news.example/poll/"}]
    out = output(sources=src).model_copy(
        update={
            "evidence_mode": "web",
            "unverified_sources": [] if forecaster_found else [src[0]["url"]],
        }
    )
    r = research(create_db(":memory:"), RolesProv(out, results=results))
    assert r.roles is not None and r.roles.adversarial is not None
    assert r.roles.adversarial.items[0].source_origin == origin


def test_a_failed_role_gives_an_incomplete_report_not_a_single_one(
    roles_on: None,
) -> None:
    r = research(create_db(":memory:"), RolesProv(fail=("adversarial",)))
    assert r.research_mode == "roles" and r.roles is not None and not r.roles.complete
    assert r.roles.adversarial is None and r.roles.resolution is not None
    assert any("adversarial" in n and "incomplete" in n for n in r.normalization_notes)


def test_a_researcher_failure_fails_the_run_and_is_charged_its_worst_case(
    roles_on: None,
) -> None:
    db, p = create_db(":memory:"), RolesProv(fail=("researcher",))
    with pytest.raises(RuntimeError, match="researcher down"):
        research(db, p)
    assert latest_report(db, make_market().id) is None
    assert usage_today(db) == worst_case(p, "roles")


# --- cache ------------------------------------------------------------------


def test_the_cache_never_crosses_modes() -> None:
    db, mid = create_db(":memory:"), make_market().id
    research(db, RolesProv())
    assert latest_report(db, mid) is not None
    set_bot_setting("research.mode", "roles")
    assert latest_report(db, mid) is None  # the single report does not stand in
    r = research(db, RolesProv())
    assert not r.from_cache and r.research_mode == "roles"
    set_bot_setting("research.mode", "single")
    s = latest_report(db, mid)
    assert s is not None and s.research_mode == "single"


# --- policy -----------------------------------------------------------------


def test_every_shipped_entry_is_display_only() -> None:
    assert POLICY and all(e.effect == "display_only" for e in POLICY.values())


def test_the_shipped_policy_changes_no_sizing(roles_on: None) -> None:
    r = research(create_db(":memory:"), RolesProv())
    assert r.roles is not None and {e.effect for e in r.roles.effects} == {
        "display_only"
    }
    assert all(e.mapped for e in r.roles.effects)
    se = sizing_effects(r)
    assert se.extra_width == 0 and not se.uncertain_reasons and not se.no_ai_size
    assert kelly_multiplier_for(r, []) == kelly_multiplier_for(
        r.model_copy(update={"roles": None}), []
    )


def test_an_unmapped_entry_is_display_only(
    roles_on: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(role_policy, "POLICY", {})
    r = research(create_db(":memory:"), RolesProv())
    assert r.roles is not None
    assert all(e.effect == "display_only" and not e.mapped for e in r.roles.effects)


@pytest.mark.parametrize(
    "effect", ["widen_range", "uncertain_multiplier", "no_ai_size"]
)
def test_effects_only_tighten(
    roles_on: None, monkeypatch: pytest.MonkeyPatch, effect: Any
) -> None:
    r = research(create_db(":memory:"), RolesProv())
    base_mult, base_reasons = kelly_multiplier_for(r, [])
    table = {k: PolicyEntry(effect, widen_pp=30) for k in POLICY}
    monkeypatch.setattr(role_policy, "POLICY", table)
    mult, reasons = kelly_multiplier_for(r, [])
    assert mult <= base_mult and set(base_reasons) <= set(reasons)
    if effect != "no_ai_size":
        assert (
            mult < base_mult
        )  # a widened range or a forced uncertain multiplier bites
    assert sizing_effects(r).extra_width >= 0
    assert r.probability_yes == 0.6  # never the probability


def test_the_policy_hash_follows_the_table(monkeypatch: pytest.MonkeyPatch) -> None:
    h = policy_hash()
    k = next(iter(POLICY))
    monkeypatch.setitem(POLICY, k, PolicyEntry("no_ai_size"))
    assert policy_hash() != h


# --- AI orders ----------------------------------------------------------------


@pytest.fixture
def ai_env(home: Path, monkeypatch: pytest.MonkeyPatch, stub_book: Any) -> Any:
    import pmbot.research as research_pkg

    holder: dict[str, Any] = {"prov": RolesProv()}
    monkeypatch.setattr(
        research_pkg, "create_research_provider", lambda model=None: holder["prov"]
    )
    stub_book([("0.48", "1000")], [("0.52", "100000")])
    holder["db"] = create_db(":memory:")
    return holder


def ai_buy(db: Any) -> Any:
    return execute_order(db, req(shares=10, source="agent", approved=True))


def test_a_complete_roles_report_sizes_like_single(roles_on: None, ai_env: Any) -> None:
    analyze(ai_env["db"])
    assert ai_buy(ai_env["db"]).status == "matched"


def test_an_incomplete_roles_report_is_refused_for_ai_orders(
    roles_on: None, ai_env: Any
) -> None:
    ai_env["prov"] = RolesProv(fail=("resolution",))
    analyze(ai_env["db"])
    with pytest.raises(OrderRejectedError, match="incomplete.*resolution"):
        ai_buy(ai_env["db"])


def test_a_no_ai_size_effect_refuses_the_order(
    roles_on: None, ai_env: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    analyze(ai_env["db"])
    monkeypatch.setitem(
        POLICY, ("resolution", "question_mismatch", "high"), PolicyEntry("no_ai_size")
    )
    with pytest.raises(
        OrderRejectedError, match="Role policy refuses AI sizing.*question_mismatch"
    ):
        ai_buy(ai_env["db"])


# --- budget -----------------------------------------------------------------


def test_daily_limit_counts_markets_not_calls(roles_on: None) -> None:
    db = create_db(":memory:")
    research(db, RolesProv())
    assert research_runs_today(db) == 1 and usage_today(db).llm_calls == 3


def test_a_run_that_might_not_fit_the_caps_is_refused_before_it_starts(
    roles_on: None,
) -> None:
    db, p = create_db(":memory:"), RolesProv()
    set_bot_setting("research.max_llm_calls_per_day", 2)  # a roles run may use 3
    with pytest.raises(ResearchBudgetExceededError, match="max_llm_calls_per_day"):
        research(db, p)
    assert p.calls == 0 and p.role_calls == 0
    set_bot_setting("research.mode", "single")  # a single run fits
    assert research(db, p).research_mode == "single"


def test_the_web_search_cap_counts_too(roles_on: None) -> None:
    set_bot_setting("research.max_web_searches_per_day", 5)  # worst case 2 + 0 + 4
    with pytest.raises(ResearchBudgetExceededError, match="max_web_searches_per_day"):
        research(create_db(":memory:"), RolesProv())


def test_scan_runs_roles_and_respects_the_caps(
    roles_on: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    p = 0.5
    markets = [
        make_market(
            id=str(i),
            slug=f"m{i}",
            yes=PmOutcome("Yes", f"y{i}", p),
            no=PmOutcome("No", f"n{i}", p),
            best_bid=0.49,
            best_ask=0.51,
            last_trade_price=p,
        )
        for i in range(3)
    ]
    prov = RolesProv(
        output(probability_yes=0.75, probability_low=0.7, probability_high=0.8)
    )
    monkeypatch.setattr(scan, "list_top_markets", lambda **_: markets)
    monkeypatch.setattr(scan, "create_research_provider", lambda model=None: prov)
    set_bot_setting("research.max_llm_calls_per_day", 6)  # two roles runs
    db = create_db(":memory:")
    r = scan.run_scan(db, limit=5, min_edge=0.0, min_liquidity=0)
    assert r.researched == 2 and r.budget_exhausted
    assert any("max_llm_calls_per_day" in s["reason"] for s in r.skipped)
    rep = latest_report(db, "0")
    assert rep is not None and rep.research_mode == "roles" and rep.roles is not None


# --- hashes, history, isolation ----------------------------------------------------


def test_role_hashes_and_the_forecast_event(home: Path, roles_on: None) -> None:
    h = role_hashes()
    assert set(h) == {"researcher", "resolution", "adversarial", "policy"}
    assert h["resolution"] != h["adversarial"]
    db = create_db(":memory:")
    research(db, RolesProv())
    ev = store.events(db, store.FORECAST)[-1]["payload"]
    assert ev["research_mode"] == "roles" and ev["role_hashes"] == h
    assert (
        ev["roles"]["complete"]
        and ev["roles"]["resolution_flags"][0]["kind"] == "question_mismatch"
    )
    assert ev["usage"]["llm_calls"] == 3


def test_a_role_prompt_change_changes_its_hash(monkeypatch: pytest.MonkeyPatch) -> None:
    h = role_prompt_hash("resolution")
    monkeypatch.setattr(role_prompts, "RESOLUTION_SYSTEM_PROMPT", "changed")
    role_prompt_hash.cache_clear()
    try:
        assert role_prompt_hash("resolution") != h
    finally:
        monkeypatch.undo()
        role_prompt_hash.cache_clear()


def test_no_role_gets_the_market_price_or_memory(roles_on: None) -> None:
    m = make_market(
        yes=PmOutcome("Yes", "y", 0.537),
        no=PmOutcome("No", "n", 0.463),
        best_bid=0.531,
        best_ask=0.543,
        last_trade_price=0.537,
    )
    p = RolesProv()
    get_research(create_db(":memory:"), m, provider=p, market_prob=0.537)
    assert set(p.prompts) == {"resolution", "adversarial"}
    for text in p.prompts.values():
        # The price as a probability (0.537, 0.543) or a percent (53.7%), not
        # digits inside a timestamp such as "...:20.537" or "...:53.732006".
        assert not re.search(r"(?<![\d:.])0\.5[34]\d*|(?<![\d:.])53\.7\s*%", text)
    src = inspect.getsource(role_prompts) + inspect.getsource(run_research)
    assert "memory" not in src.replace("forecast memory", "")


# --- settings, rendering, schema -------------------------------------------------


def test_research_mode_only_takes_single_or_roles() -> None:
    assert coerce_setting("research.mode", "roles") == "roles"
    with pytest.raises(ValueError, match="research.mode must be one of single, roles"):
        coerce_setting("research.mode", "debate")


def test_a_stored_unknown_mode_is_a_config_problem() -> None:
    path = app_path("config.json")
    data = json.loads(path.read_text())
    data["research.mode"] = "debate"
    path.write_text(json.dumps(data))
    reset_bot_config_cache()
    assert "research.mode" in (config_problem() or "")


def test_analyze_shows_the_roles_and_their_effect(
    home: Path, roles_on: None, monkeypatch: pytest.MonkeyPatch, stub_book: Any
) -> None:
    import pmbot.research as research_pkg
    from pmbot.commands.analyze import render_analyze

    monkeypatch.setattr(
        research_pkg,
        "create_research_provider",
        lambda model=None: RolesProv(fail=("adversarial",)),
    )
    stub_book([("0.48", "1000")], [("0.52", "100000")])
    text = render_analyze(analyze(create_db(":memory:")))
    assert "Research roles" in text and "question mismatch (high)" in text
    assert "[display only]" in text and "Incomplete" in text


def test_schema_v7() -> None:
    db = create_db(":memory:")
    cols = {r[1] for r in db.execute("PRAGMA table_info(research_reports)")}
    assert "research_mode" in cols
    assert db.execute("SELECT COUNT(*) FROM research_usage").fetchone()[0] == 0


# --- review fixes -------------------------------------------------------------


def test_a_change_to_the_shared_template_changes_both_role_hashes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import pmbot.research.prompt as prompt_mod

    before = (role_prompt_hash("resolution"), role_prompt_hash("adversarial"))

    def research_user_prompt(s: Any, today: Any = None) -> str:  # a different template
        return "changed"

    monkeypatch.setattr(prompt_mod, "research_user_prompt", research_user_prompt)
    role_prompt_hash.cache_clear()
    try:
        after = (role_prompt_hash("resolution"), role_prompt_hash("adversarial"))
    finally:
        monkeypatch.undo()
        role_prompt_hash.cache_clear()
    assert after[0] != before[0] and after[1] != before[1]


def test_a_failed_role_is_charged_its_worst_case(roles_on: None) -> None:
    db = create_db(":memory:")
    r = research(db, RolesProv(fail=("adversarial",)))
    assert r.roles is not None
    adv = next(x for x in r.roles.runs if x.role == "adversarial")
    assert (
        adv.charged == "worst_case"
        and adv.usage["llm_calls"] == 1
        and adv.usage["web_searches"] == 4
    )
    # researcher (1 call, 3 searches) + resolution (1, 0) + the failed reviewer's worst case (1, 4)
    assert usage_today(db) == Usage(llm_calls=3, web_searches=7)
    assert db.execute("SELECT charged FROM research_usage").fetchone()[0] == "partial"


def test_eval_scores_only_the_active_mode() -> None:
    from pmbot.eval.forecast import evaluate_forecasts

    db = create_db(":memory:")
    research(db, RolesProv())
    set_bot_setting("research.mode", "roles")
    research(db, RolesProv())
    research(db, RolesProv(), market=make_market(id="502", slug="other"))
    ev = evaluate_forecasts(db, days=30)
    assert ev.overview.total_forecasts == 2
    assert any(
        "research.mode=roles" in w and "1 report(s) of the other mode" in w
        for w in ev.warnings
    )


def test_analyze_shows_the_effect_of_the_current_table(
    home: Path, roles_on: None, monkeypatch: pytest.MonkeyPatch, stub_book: Any
) -> None:
    import pmbot.research as research_pkg
    from pmbot.commands.analyze import render_analyze

    monkeypatch.setattr(
        research_pkg, "create_research_provider", lambda model=None: RolesProv()
    )
    stub_book([("0.48", "1000")], [("0.52", "100000")])
    db = create_db(":memory:")
    analyze(db)
    stored = policy_hash()
    monkeypatch.setitem(
        POLICY, ("resolution", "question_mismatch", "high"), PolicyEntry("no_ai_size")
    )
    text = render_analyze(analyze(db))  # the cached report, the new table
    assert "[no AI sizing]" in text and f"made under {stored}" in text
