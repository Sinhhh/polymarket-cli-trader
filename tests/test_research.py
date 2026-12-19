"""Research cache freshness (time and price move) and market-odds anchoring detection."""

from __future__ import annotations

from typing import Any

import pytest

from conftest import make_market
from pmbot.db import create_db, now_sec
from pmbot.research import cache_stale_reason, get_research, latest_report
from pmbot.research.anchoring import anchoring_warning, market_odds_mentions
from pmbot.research.types import ResearchOutput, ResearchSubject
from pmbot.utils.bot_config import set_bot_setting


def make_output(**over: Any) -> ResearchOutput:
    base: dict[str, Any] = {
        "probability_yes": 0.6,
        "confidence": "moderate",
        "evidence_grade": "B",
        "base_rate": "Incumbents win about half of such contests.",
        "summary": "Recent polling and fundraising favour X.",
        "resolution_notes": "Resolves on the official result.",
        "drivers": [
            {"claim": "Strong polling lead", "direction": "yes", "impact": "high"}
        ],
        "catalysts": [{"date": "2027-01-10", "event": "Debate", "impact": "moderate"}],
        "sources": [{"title": "Poll tracker", "url": "https://example.org/polls"}],
    }
    base.update(over)
    return ResearchOutput(**base)


class FakeProvider:
    name = "fake"
    model = "fake-1"

    def __init__(self, p: float = 0.6) -> None:
        self.p = p
        self.calls = 0

    def research(self, subject: ResearchSubject) -> ResearchOutput:
        self.calls += 1
        return make_output(probability_yes=self.p)


class TestPriceMoveStaleness:
    def seed(self, market_prob: float = 0.40) -> tuple[Any, FakeProvider]:
        db = create_db(":memory:")
        prov = FakeProvider()
        get_research(db, make_market(), provider=prov, market_prob=market_prob)
        assert prov.calls == 1
        return db, prov

    def test_fresh_when_price_barely_moved(self) -> None:
        db, prov = self.seed(0.40)
        r = get_research(db, make_market(), provider=prov, market_prob=0.44)
        assert prov.calls == 1 and r is not None and r.from_cache

    def test_exactly_at_threshold_is_still_fresh(self) -> None:
        db, prov = self.seed(0.40)
        get_research(db, make_market(), provider=prov, market_prob=0.45)
        assert prov.calls == 1

    def test_refreshes_after_a_big_move(self) -> None:
        db, prov = self.seed(0.40)
        r = get_research(db, make_market(), provider=prov, market_prob=0.47)
        assert prov.calls == 2
        assert r is not None and not r.from_cache
        assert r.refresh_reason and "+7.0pp" in r.refresh_reason
        assert r.market_prob_at == pytest.approx(0.47)

    def test_moves_down_count_too(self) -> None:
        db, prov = self.seed(0.40)
        get_research(db, make_market(), provider=prov, market_prob=0.30)
        assert prov.calls == 2

    def test_threshold_is_a_setting(self) -> None:
        db, prov = self.seed(0.40)
        set_bot_setting("research.max_price_move", 0.1)
        get_research(db, make_market(), provider=prov, market_prob=0.47)
        assert prov.calls == 1

    def test_unknown_price_falls_back_to_time(self) -> None:
        db, prov = self.seed(0.40)
        get_research(db, make_market(), provider=prov, market_prob=None)
        assert prov.calls == 1

    def test_budget_exhausted_returns_stale_report_with_reason(self) -> None:
        db, prov = self.seed(0.40)
        set_bot_setting("research.daily_limit", 1)
        r = get_research(db, make_market(), provider=prov, market_prob=0.60)
        assert prov.calls == 1
        assert r is not None and r.from_cache
        assert r.stale_reason and "moved" in r.stale_reason

    def test_cache_only_reports_why_it_is_stale(self) -> None:
        db, prov = self.seed(0.40)
        r = get_research(
            db, make_market(), provider=prov, market_prob=0.60, cache_only=True
        )
        assert prov.calls == 1 and r is not None and r.stale_reason

    def test_expired_report_is_stale(self) -> None:
        db, _ = self.seed(0.40)
        r = latest_report(db, make_market().id)
        assert r is not None
        assert cache_stale_reason(r, 0.40, now=now_sec()) is None
        assert cache_stale_reason(r, 0.40, now=r.expires_at) == "expired"

    def test_cached_report_keeps_price_at_research_time(self) -> None:
        db, _ = self.seed(0.40)
        r = latest_report(db, make_market().id)
        assert r is not None and r.market_prob_at == pytest.approx(0.40)


class TestMarketOddsMentions:
    def test_clean_report_has_no_mentions(self) -> None:
        assert market_odds_mentions(make_output()) == []
        assert anchoring_warning([]) is None

    def test_detects_other_prediction_markets(self) -> None:
        r = make_output(
            summary="Kalshi showed about 18% for this outcome, in line with Polymarket."
        )
        assert market_odds_mentions(r) == ["Polymarket", "Kalshi"]

    def test_detects_bookmaker_odds_in_drivers_and_sources(self) -> None:
        r = make_output(
            drivers=[
                {
                    "claim": "Bookmakers have Real Madrid as second favourite",
                    "direction": "yes",
                    "impact": "moderate",
                }
            ],
            sources=[
                {
                    "title": "Oddschecker: Champions League winner odds",
                    "url": "https://www.oddschecker.com/football/champions-league",
                }
            ],
        )
        assert set(market_odds_mentions(r)) == {"Oddschecker", "bookmakers"}

    def test_detects_implied_probability_phrasing(self) -> None:
        r = make_output(
            base_rate="Betting odds imply roughly a 30% implied probability."
        )
        assert {"betting odds", "implied probability"} <= set(market_odds_mentions(r))

    def test_ignores_resolution_notes_and_ordinary_prose(self) -> None:
        r = make_output(
            resolution_notes="Polymarket resolves this via the UMA oracle.",
            summary="Bitcoin's market price of $44k is near the pinnacle of this cycle.",
        )
        assert market_odds_mentions(r) == []

    @pytest.mark.parametrize(
        "over",
        [
            {
                "sources": [
                    {
                        "title": "Polymarket Documentation",
                        "url": "https://docs.polymarket.com/x",
                    }
                ]
            },
            {
                "sources": [
                    {"title": "Odds tracker", "url": "https://www.oddschecker.com/x"}
                ]
            },
            {"summary": "The question resolves under Polymarket rules."},
            {"summary": "The Kalshi CEO said the exchange will list more markets."},
            {"base_rate": "Prediction markets have grown fast since 2024."},
        ],
    )
    def test_platform_mention_without_price_is_not_anchoring(
        self, over: dict[str, Any]
    ) -> None:
        assert market_odds_mentions(make_output(**over)) == []

    @pytest.mark.parametrize(
        "text,label",
        [
            ("Kalshi has this at 18%.", "Kalshi"),
            ("It was trading at 62¢ on Polymarket last week.", "Polymarket"),
            ("Betfair has the champion at 5/1.", "Betfair"),
            ("Prediction markets price this as a toss-up.", "prediction market"),
        ],
    )
    def test_platform_with_price_is_anchoring(self, text: str, label: str) -> None:
        assert label in market_odds_mentions(make_output(summary=text))

    def test_price_in_another_sentence_does_not_count(self) -> None:
        r = make_output(
            summary="Kalshi lists this question. Turnout was 64% last time."
        )
        assert market_odds_mentions(r) == []

    def test_warning_names_the_sources(self) -> None:
        w = anchoring_warning(["Kalshi", "bookmakers"])
        assert w and "Kalshi, bookmakers" in w and "anchored" in w


class TestAnalyzeSurfacesBoth:
    def test_warnings_reach_json_and_text(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        import pmbot.research as research
        from pmbot.cli.json_out import to_jsonable
        from pmbot.commands.analyze import analyze_market, render_analyze

        anchored = make_output(summary="Kalshi showed about 55% for this.")

        class AnchoredProvider(FakeProvider):
            def research(self, subject: ResearchSubject) -> ResearchOutput:
                self.calls += 1
                return anchored

        prov = AnchoredProvider()
        monkeypatch.setattr(
            research, "create_research_provider", lambda model=None: prov
        )
        db = create_db(":memory:")

        first = analyze_market(db, make_market(), paper=True)
        assert first.market_odds_mentions == ["Kalshi"]
        data = to_jsonable(first)
        assert data["market_odds_mentions"] == ["Kalshi"]
        assert any("anchored" in w for w in data["warnings"])

        # The market moves 10pp: the cached report is replaced, and the text says why.
        moved = make_market(best_bid=0.59, best_ask=0.61, last_trade_price=0.6)
        second = analyze_market(db, moved, paper=True)
        assert prov.calls == 2
        assert (
            second.report.refresh_reason and "+10.0pp" in second.report.refresh_reason
        )
        assert "re-researched: market moved" in render_analyze(second)
