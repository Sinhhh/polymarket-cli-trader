"""`pmbot review`: decision rules, liquidation estimate, market fetching, and the
guarantee that it never places an order."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace as NS
from typing import Any

import pytest

from conftest import make_market
from pmbot.cli.parse_args import parse_args, parse_trade_args
from pmbot.commands import review as review_mod
from pmbot.commands.review import (
    build_review,
    render_review,
    review_position,
    suggested_sell,
)
from pmbot.db import create_db, now_sec
from pmbot.db.repo import apply_buy_fill
from pmbot.polymarket.types import BookLevel, PmOrderBook, PmOutcome
from pmbot.research.types import ResearchReport
from pmbot.trading.liquidation import estimate_liquidation
from pmbot.utils.bot_config import set_bot_setting

NOW = 1_800_000_000.0


def book(bids: list[tuple[float, float]], asset: str = "yes-asset") -> PmOrderBook:
    lv = [BookLevel(price=p, size=s) for p, s in bids]
    return PmOrderBook(
        asset, lv, [], lv[0].price if lv else None, None, None, None, NOW - 5
    )


def report(**over: Any) -> ResearchReport:
    base: dict[str, Any] = {
        "probability_yes": 0.7,
        "confidence": "moderate",
        "evidence_grade": "B",
        "base_rate": "",
        "summary": "",
        "resolution_notes": "",
        "drivers": [],
        "catalysts": [],
        "sources": [],
        "probability_low": 0.6,
        "probability_high": 0.8,
        "invalidation": ["Key witness recants"],
        "id": 1,
        "market_id": "501",
        "provider": "fake",
        "model": "fake-1",
        "created_at": int(NOW) - 3600,
        "expires_at": int(NOW) + 3600,
        "from_cache": True,
    }
    base.update(over)
    return ResearchReport(**base)


def pos(**over: Any) -> dict[str, Any]:
    base: dict[str, Any] = {
        "market_id": "501",
        "slug": "will-x-happen",
        "question": "Will X happen?",
        "asset_id": "yes-asset",
        "side": "yes",
        "shares": 100.0,
        "avg_price": 0.5,
    }
    base.update(over)
    return base


def far_end() -> str:
    return (datetime.fromtimestamp(NOW, UTC) + timedelta(days=20)).isoformat()


def run(
    *,
    p: dict[str, Any] | None = None,
    market: Any = "default",
    rep: Any = "default",
    bids: list[tuple[float, float]] | None = None,
    paper: bool = True,
    **kw: Any,
) -> Any:
    m = make_market(end_date=far_end()) if market == "default" else market
    r = report() if rep == "default" else rep
    p = p or pos()
    liq = (
        estimate_liquidation(book(bids), p["shares"], fee=m.fee if m else None)
        if bids is not None
        else None
    )
    return review_position(p, m, r, liq, paper=paper, now=NOW, **kw)


class TestLiquidation:
    def test_vwap_over_levels(self) -> None:
        e = estimate_liquidation(
            book([(0.8, 10), (0.79, 20), (0.78, 70), (0.75, 400)]), 500
        )
        assert e.liquidatable_shares == 500 and e.unliquidated_shares == 0
        assert e.gross_vwap == pytest.approx((8 + 15.8 + 54.6 + 300) / 500)
        assert e.levels_used == 4 and e.net_proceeds is None

    def test_insufficient_depth_is_not_extrapolated(self) -> None:
        e = estimate_liquidation(book([(0.8, 60), (0.7, 40)]), 500)
        assert e.liquidatable_shares == 100 and e.unliquidated_shares == 400
        assert e.gross_proceeds == pytest.approx(48 + 28)
        assert e.gross_vwap == pytest.approx(0.76)  # over the 100 shares only

    def test_empty_book(self) -> None:
        e = estimate_liquidation(book([]), 50)
        assert (
            e.liquidatable_shares == 0 and e.gross_vwap is None and e.best_bid is None
        )


class TestRules:
    def test_unknown_when_market_missing_or_api_failed(self) -> None:
        assert run(market=None).action == "UNKNOWN"
        r = run(market=None, market_error="TimeoutError: read timed out")
        assert r.action == "UNKNOWN" and "TimeoutError" in r.reason

    def test_settle_only_with_a_final_outcome(self) -> None:
        resolved = make_market(
            closed=True,
            yes=PmOutcome("Yes", "yes-asset", 1),
            no=PmOutcome("No", "no-asset", 0),
        )
        r = run(market=resolved, bids=[(0.99, 100)])
        assert r.action == "SETTLE" and "won" in r.reason
        lost = run(p=pos(side="no", asset_id="no-asset"), market=resolved)
        assert lost.action == "SETTLE" and "lost" in lost.reason

    def test_closed_but_unresolved_waits(self) -> None:
        closed = make_market(
            closed=True,
            yes=PmOutcome("Yes", "yes-asset", 0.6),
            no=PmOutcome("No", "no-asset", 0.4),
        )
        assert run(market=closed).action == "WAIT RESOLUTION"

    def test_no_report_needs_research(self) -> None:
        r = run(rep=None, bids=[(0.6, 500)])
        assert r.action == "RESEARCH" and r.best_bid == 0.6  # numbers still shown

    def test_stale_report_is_never_shown_as_fresh(self) -> None:
        r = run(rep=report(stale_reason="market moved +7.0pp"), bids=[(0.6, 500)])
        assert r.action == "REFRESH" and "+7.0pp" in r.reason
        assert r.report_stale_reason == "market moved +7.0pp"

    def test_no_bids(self) -> None:
        assert run(bids=[]).action == "NO EXIT LIQUIDITY"
        r = run(bids=None, book_error="HTTPError: 503")
        assert r.action == "NO EXIT LIQUIDITY" and "503" in r.reason

    def test_exit_when_selling_beats_holding(self) -> None:
        r = run(
            rep=report(probability_yes=0.6, probability_low=0.5, probability_high=0.7),
            bids=[(0.65, 500)],
        )
        assert r.action == "EXIT"
        assert r.hold_edge == pytest.approx(-0.05)
        assert (
            r.suggested_command
            == "pmbot sell will-x-happen 100 yes --paper --slippage 0.02"
        )

    def test_small_negative_edge_inside_buffer_is_reassess(self) -> None:
        r = run(
            rep=report(probability_yes=0.6, probability_low=0.5, probability_high=0.7),
            bids=[(0.605, 500)],
        )
        assert r.action == "REASSESS" and r.suggested_command

    def test_reassess_when_edge_is_thin_even_at_a_loss(self) -> None:
        """Bought at 0.80, bid 0.65, model 0.66: +1pp edge. Not a 'take profit'."""
        r = run(
            p=pos(avg_price=0.8),
            rep=report(
                probability_yes=0.66, probability_low=0.6, probability_high=0.72
            ),
            bids=[(0.65, 500)],
        )
        assert r.action == "REASSESS"
        assert r.est_pnl == pytest.approx(100 * (0.65 - 0.8))

    def test_hold_and_uncertain_hold(self) -> None:
        assert run(bids=[(0.6, 500)]).action == "HOLD"
        r = run(
            rep=report(probability_yes=0.7, probability_low=0.55, probability_high=0.8),
            bids=[(0.6, 500)],
        )
        assert r.action == "HOLD" and r.uncertain and "uncertain" in r.reason
        assert r.hold_edge_low == pytest.approx(-0.05)

    def test_missing_range_skips_uncertainty_rule(self) -> None:
        r = run(
            rep=report(probability_low=None, probability_high=None), bids=[(0.6, 500)]
        )
        assert r.action == "HOLD" and not r.uncertain and r.prob_low_held is None

    def test_watch_near_expected_end(self) -> None:
        soon = (datetime.fromtimestamp(NOW, UTC) + timedelta(hours=5)).isoformat()
        r = run(market=make_market(end_date=soon), bids=[(0.6, 500)])
        assert r.action == "WATCH" and "expected end in 5h" in r.reason

    def test_missing_end_date_skips_watch(self) -> None:
        assert (
            run(market=make_market(end_date=None), bids=[(0.6, 500)]).action == "HOLD"
        )

    def test_no_side_uses_its_own_book_and_mirrored_range(self) -> None:
        r = run(
            p=pos(side="no", asset_id="no-asset"),
            rep=report(probability_yes=0.3, probability_low=0.2, probability_high=0.4),
            bids=[(0.6, 500)],
        )
        assert r.model_prob_held == pytest.approx(0.7)
        assert (r.prob_low_held, r.prob_high_held) == (
            pytest.approx(0.6),
            pytest.approx(0.8),
        )
        assert r.hold_edge == pytest.approx(0.1) and r.action == "HOLD"

    def test_partial_depth_limits_the_suggestion(self) -> None:
        r = run(
            rep=report(probability_yes=0.6, probability_low=0.5, probability_high=0.7),
            bids=[(0.7, 30)],
        )
        assert r.action == "EXIT" and r.unliquidated_shares == 70
        assert " 30 yes " in (r.suggested_command or "")

    def test_kill_switch_does_not_block_a_sell_suggestion(self) -> None:
        set_bot_setting("mandate.kill_switch", True)
        r = run(
            rep=report(probability_yes=0.6, probability_low=0.5, probability_high=0.7),
            bids=[(0.7, 500)],
        )
        assert r.action == "EXIT" and r.suggestion_blocked is None

    def test_thresholds_are_settings(self) -> None:
        set_bot_setting("review.min_hold_edge", 0.15)
        assert run(bids=[(0.6, 500)]).action == "REASSESS"  # +10pp < 15pp


class TestSuggestedCommand:
    @pytest.mark.parametrize("paper,flag", [(True, "--paper"), (False, "--live")])
    def test_mode_is_explicit_and_parses(self, paper: bool, flag: str) -> None:
        cmd = suggested_sell("will-x-happen", 12.349, "no", paper)
        assert cmd == f"pmbot sell will-x-happen 12.34 no {flag} --slippage 0.02"
        a = parse_args(cmd.split()[1:])
        t = parse_trade_args(a)
        assert (t.ref, t.shares, t.price, t.side) == (
            "will-x-happen",
            12.34,
            None,
            "no",
        )
        assert a.slippage == pytest.approx(0.02) and (
            a.paper if paper else a.paper is False
        )

    def test_no_limit_price_from_vwap(self) -> None:
        r = run(
            rep=report(probability_yes=0.6, probability_low=0.5, probability_high=0.7),
            bids=[(0.8, 10), (0.75, 490)],
        )
        t = parse_trade_args(parse_args((r.suggested_command or "").split()[1:]))
        assert t.price is None  # marketable: execute_order prices it from a fresh book


def fill(**over: Any) -> Any:
    f: dict[str, Any] = {
        "market_id": "501",
        "slug": "will-x-happen",
        "question": "Will X happen?",
        "category": "Politics",
        "event_id": "77",
        "asset_id": "yes-asset",
        "side": "yes",
        "shares": 100,
        "price": 0.5,
        "paper": True,
        "model_prob": 0.7,
        "market_prob": 0.5,
    }
    f.update(over)
    return f


class TestBuildReview:
    @pytest.fixture
    def env(self, monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
        calls: dict[str, Any] = {"books": [], "research": 0, "orders": 0}
        markets = {
            "501": make_market(
                end_date=far_end(), best_bid=0.59, best_ask=0.61, last_trade_price=0.6
            )
        }

        def fake_fetch(ids: list[str], *, closed: bool | None) -> Any:
            assert closed is None
            from pmbot.polymarket.public import MarketFetch

            return MarketFetch(
                {i: markets[i] for i in ids if i in markets},
                [i for i in ids if i not in markets],
            )

        def fake_book(asset_id: str) -> PmOrderBook:
            calls["books"].append(asset_id)
            return book([(0.6, 1000)], asset_id)

        class Prov:
            name, model = "fake", "fake-1"

            def research(self, subject: Any) -> Any:
                calls["research"] += 1
                from pmbot.research.types import ResearchOutput

                return ResearchOutput(
                    **{
                        k: v
                        for k, v in report().model_dump().items()
                        if k in ResearchOutput.model_fields
                    }
                )

        def no_orders(*a: Any, **k: Any) -> Any:
            calls["orders"] += 1
            raise AssertionError("review must never place an order")

        import pmbot.research as research
        import pmbot.trading.orders as orders

        monkeypatch.setattr(review_mod, "fetch_markets_by_ids", fake_fetch)
        monkeypatch.setattr(review_mod, "fetch_order_book", fake_book)
        monkeypatch.setattr(
            research, "create_research_provider", lambda model=None: Prov()
        )
        monkeypatch.setattr(orders, "execute_order", no_orders)
        return calls

    def test_cache_only_by_default(self, env: dict[str, Any]) -> None:
        db = create_db(":memory:")
        apply_buy_fill(db, fill())
        d = build_review(db, paper=True)
        assert [r.action for r in d.rows] == ["RESEARCH"]
        assert env["research"] == 0 and any("--refresh" in n for n in d.notes)

    def test_refresh_researches_each_market_once(self, env: dict[str, Any]) -> None:
        db = create_db(":memory:")
        apply_buy_fill(db, fill())
        apply_buy_fill(db, fill(side="no", asset_id="no-asset", price=0.4))
        d = build_review(db, paper=True, refresh=True)
        assert env["research"] == 1
        assert sorted(env["books"]) == [
            "no-asset",
            "yes-asset",
        ]  # one book per held token
        assert {r.side for r in d.rows} == {"yes", "no"}
        assert any("1 market(s) need research" in n for n in d.notes)
        # A second refresh finds the report fresh and spends nothing.
        build_review(db, paper=True, refresh=True)
        assert env["research"] == 1

    def test_refresh_stops_at_the_budget(self, env: dict[str, Any]) -> None:
        set_bot_setting("research.daily_limit", 0)
        db = create_db(":memory:")
        apply_buy_fill(db, fill())
        d = build_review(db, paper=True, refresh=True)
        assert env["research"] == 0 and d.rows[0].action == "RESEARCH"
        assert any("budget used up" in n for n in d.notes)

    def test_modes_are_separate(self, env: dict[str, Any]) -> None:
        db = create_db(":memory:")
        apply_buy_fill(db, fill())
        apply_buy_fill(db, fill(paper=False))
        assert len(build_review(db, paper=True).rows) == 1
        live = build_review(db, paper=False)
        assert len(live.rows) == 1 and any("pmbot sync" in x for x in live.limitations)

    def test_never_places_an_order_and_renders(self, env: dict[str, Any]) -> None:
        db = create_db(":memory:")
        apply_buy_fill(db, fill(shares=100, price=0.7))
        d = build_review(db, paper=True, refresh=True)
        text = render_review(d)
        assert env["orders"] == 0
        assert "local ledger only" in text and "Position review (paper)" in text

    def test_empty_ledger(self, env: dict[str, Any]) -> None:
        d = build_review(create_db(":memory:"), paper=True)
        assert d.rows == [] and "No open positions" in render_review(d)


class TestFetchMarketsByIds:
    def test_none_queries_open_and_closed(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        import pmbot.polymarket.public as public

        seen: list[Any] = []
        data = {False: [make_market(id="1")], True: [make_market(id="2", closed=True)]}

        def list_markets(
            *, ids: list[int], closed: bool | None, page_size: int, **_: Any
        ) -> Any:
            seen.append(closed)
            return NS(first_page=lambda: NS(items=data[bool(closed)]))

        monkeypatch.setattr(public, "normalize_market", lambda m: m)
        public.set_public_client_for_tests(NS(list_markets=list_markets))
        try:
            res = public.fetch_markets_by_ids(
                ["1", "2", "3", "not-a-number"], closed=None
            )
        finally:
            public.set_public_client_for_tests(None)
        assert seen == [False, True]
        assert set(res.markets) == {"1", "2"}
        assert res.missing == ["3", "not-a-number"] and res.error is None

    def test_errors_are_reported_not_swallowed(self) -> None:
        import pmbot.polymarket.public as public

        def boom(**_: Any) -> Any:
            raise TimeoutError("read timed out")

        public.set_public_client_for_tests(NS(list_markets=boom))
        try:
            res = public.fetch_markets_by_ids(["1"], closed=True)
        finally:
            public.set_public_client_for_tests(None)
        assert res.markets == {} and res.error and "TimeoutError" in res.error


def test_parser_accepts_review() -> None:
    assert parse_args(["review"]).command == "review"
    a = parse_args(["review", "--paper", "--json"])
    assert a.paper and a.json
    assert parse_args(["review", "--refresh"]).refresh


def test_now_sec_is_int() -> None:  # review compares epoch seconds
    assert isinstance(now_sec(), int)
