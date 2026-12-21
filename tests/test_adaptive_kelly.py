"""Kelly multiplier adapted to research uncertainty, and the conservative-edge warning."""

from __future__ import annotations

from typing import Any

import pytest

from conftest import make_market
from pmbot.polymarket.types import NO_FEES
from pmbot.research.types import ResearchOutput
from pmbot.risk.kelly import kelly_core, kelly_for_market, kelly_multiplier_for
from pmbot.utils.bot_config import coerce_setting, set_bot_setting

METHODS = [
    {"method": "base_rate", "probability": 0.55, "note": "n"},
    {"method": "decomposition", "probability": 0.6, "note": "n"},
    {"method": "evidence", "probability": 0.62, "note": "n"},
]


def report(**over: Any) -> ResearchOutput:
    base: dict[str, Any] = {
        "probability_yes": 0.6,
        "confidence": "moderate",
        "evidence_grade": "B",
        "base_rate": "",
        "summary": "",
        "resolution_notes": "",
        "drivers": [],
        "catalysts": [],
        "sources": [],
        "probability_low": 0.52,
        "probability_high": 0.68,
        "method_estimates": METHODS,
        "invalidation": ["x"],
    }
    base.update(over)
    return ResearchOutput(**base)


class TestMultiplier:
    def test_solid_report_keeps_half_kelly(self) -> None:
        assert kelly_multiplier_for(report(), []) == (0.5, [])

    @pytest.mark.parametrize(
        "over,mentions,reason",
        [
            ({"confidence": "low"}, [], "low confidence"),
            ({"evidence_grade": "C"}, [], "evidence C"),
            ({"evidence_grade": "D"}, [], "evidence D"),
            ({}, ["Kalshi"], "possible market-price anchoring"),
            ({"probability_low": 0.4, "probability_high": 0.7}, [], "range 30pp wide"),
            (
                {"probability_low": None, "probability_high": None},
                [],
                "probability range unavailable",
            ),
            ({"method_estimates": METHODS[:2]}, [], "insufficient method estimates"),
            (
                {
                    "method_estimates": [
                        {**METHODS[0], "probability": 0.2},
                        *METHODS[1:],
                    ]
                },
                [],
                "methods disagree",
            ),
        ],
    )
    def test_each_trigger_drops_to_quarter(
        self, over: dict[str, Any], mentions: list[str], reason: str
    ) -> None:
        m, reasons = kelly_multiplier_for(report(**over), mentions)
        assert m == 0.25 and reasons == [reason]

    def test_several_triggers_all_reported(self) -> None:
        m, reasons = kelly_multiplier_for(
            report(confidence="low", evidence_grade="D"), ["Kalshi"]
        )
        assert m == 0.25
        assert reasons == [
            "low confidence",
            "evidence D",
            "possible market-price anchoring",
        ]

    def test_legacy_report_is_uncertain(self) -> None:
        legacy = report(
            probability_low=None, probability_high=None, method_estimates=[]
        )
        m, reasons = kelly_multiplier_for(legacy, [])
        assert m == 0.25
        assert {
            "probability range unavailable",
            "insufficient method estimates",
        } <= set(reasons)

    def test_never_raises_a_lower_base(self) -> None:
        set_bot_setting("risk.kelly_multiplier", 0.2)
        assert kelly_multiplier_for(report(confidence="low"), [])[0] == 0.2
        assert kelly_multiplier_for(report(), [])[0] == 0.2

    def test_uncertain_multiplier_is_a_setting(self) -> None:
        set_bot_setting("risk.kelly_multiplier_uncertain", 0.1)
        assert kelly_multiplier_for(report(confidence="low"), [])[0] == 0.1

    @pytest.mark.parametrize(
        "key",
        [
            "risk.kelly_multiplier_uncertain",
            "research.max_range_width",
            "research.max_method_spread",
        ],
    )
    @pytest.mark.parametrize("raw", ["0", "-0.1", "1.5"])
    def test_invalid_config_rejected(self, key: str, raw: str) -> None:
        with pytest.raises(ValueError, match="fraction"):
            coerce_setting(key, raw)
        assert coerce_setting(key, "0.3") == 0.3


BASE: dict[str, Any] = {"bankroll": 1000, "max_position_pct": 1.0, "min_edge": 0.05}


class TestSizing:
    def test_quarter_kelly_halves_the_shares(self) -> None:
        half = kelly_core(
            fee=NO_FEES, model_prob=0.6, yes_ask=0.4, no_ask=0.6, multiplier=0.5, **BASE
        )
        quarter = kelly_core(
            fee=NO_FEES,
            model_prob=0.6,
            yes_ask=0.4,
            no_ask=0.6,
            multiplier=0.25,
            **BASE,
        )
        assert quarter.adjusted_fraction == pytest.approx(half.adjusted_fraction / 2)
        assert quarter.shares == pytest.approx(half.shares / 2, abs=0.01)
        assert quarter.multiplier == 0.25

    def test_multiplier_recorded_when_sizing_skipped(self) -> None:
        k = kelly_core(
            fee=NO_FEES,
            model_prob=0.42,
            yes_ask=0.4,
            no_ask=0.6,
            multiplier=0.25,
            multiplier_reasons=["evidence C"],
            **BASE,
        )
        assert k.skipped_reason and k.shares == 0
        assert k.multiplier == 0.25 and k.multiplier_reasons == ["evidence C"]

    @pytest.mark.parametrize(
        "side_prob,yes_ask,no_ask,prob_range,expected",
        [
            (0.6, 0.45, 0.6, (0.4, 0.7), 0.4 - 0.45),  # YES: low − ask
            (0.3, 0.6, 0.6, (0.2, 0.45), (1 - 0.45) - 0.6),  # NO: (1 − high) − ask
        ],
    )
    def test_conservative_edge(
        self,
        side_prob: float,
        yes_ask: float,
        no_ask: float,
        prob_range: tuple[float, float],
        expected: float,
    ) -> None:
        k = kelly_core(
            fee=NO_FEES,
            model_prob=side_prob,
            yes_ask=yes_ask,
            no_ask=no_ask,
            multiplier=0.5,
            prob_range=prob_range,
            **BASE,
        )
        assert k.conservative_edge == pytest.approx(expected)
        assert (
            k.shares > 0
        )  # a warning input only: sizing still uses the point estimate

    def test_kelly_for_market_passes_overrides(self) -> None:
        m = make_market(best_bid=0.39, best_ask=0.4)
        k = kelly_for_market(
            m,
            0.6,
            1000,
            multiplier=0.25,
            multiplier_reasons=["evidence C"],
            prob_range=(0.5, 0.7),
        )
        assert k.multiplier == 0.25 and k.conservative_edge == pytest.approx(0.1)


class TestAnalyzeWarnsOnConservativeEdge:
    def test_warning_when_edge_vanishes_at_range_end(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        import pmbot.research as research
        from pmbot.cli.json_out import to_jsonable
        from pmbot.commands.analyze import analyze_market, render_analyze
        from pmbot.db import create_db

        out = report(probability_yes=0.6, probability_low=0.45, probability_high=0.65)

        class Prov:
            name, model = "fake", "fake-1"

            def research(self, subject: Any) -> ResearchOutput:
                return out

        monkeypatch.setattr(
            research, "create_research_provider", lambda model=None: Prov()
        )
        d = analyze_market(
            create_db(":memory:"), make_market(best_bid=0.49, best_ask=0.5), paper=True
        )
        assert d.kelly is not None and d.kelly.shares > 0
        # A 20pp range is at (not over) the limit, so half-Kelly still applies.
        assert d.kelly.multiplier == 0.5 and d.kelly.multiplier_reasons == []
        data = to_jsonable(d)
        assert any("conservative edge -5.0pp" in w for w in data["warnings"])
        assert "Multiplier:" in render_analyze(d)
