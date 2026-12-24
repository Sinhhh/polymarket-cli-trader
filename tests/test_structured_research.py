"""Structured research output: range, method estimates, invalidation, normalization,
schema strictness and backward compatibility with cached reports."""

from __future__ import annotations

import json
from typing import Any

import pytest

from conftest import make_market
from pmbot.db import create_db
from pmbot.research import get_research, latest_report
from pmbot.research.parse import parse_research_json
from pmbot.research.prompt import RESEARCH_SYSTEM_PROMPT, research_user_prompt
from pmbot.research.types import (
    RESEARCH_JSON_SCHEMA,
    ResearchOutput,
    ResearchSubject,
    method_status,
    range_width,
)

METHODS = [
    {"method": "base_rate", "probability": 0.55, "note": "Incumbents win ~55%."},
    {
        "method": "decomposition",
        "probability": 0.58,
        "note": "Nominated 0.9 × wins 0.65.",
    },
    {"method": "evidence", "probability": 0.62, "note": "Polling lead of 4 points."},
]


def answer(**over: Any) -> dict[str, Any]:
    base: dict[str, Any] = {
        "probability_yes": 0.6,
        "confidence": "moderate",
        "evidence_grade": "B",
        "base_rate": "Incumbents win about half of such contests.",
        "summary": "Recent polling favours X.",
        "resolution_notes": "Resolves on the official result.",
        "drivers": [{"claim": "Polling lead", "direction": "yes", "impact": "high"}],
        "catalysts": [],
        "sources": [{"title": "Poll tracker", "url": "https://example.org/polls"}],
        "probability_low": 0.5,
        "probability_high": 0.7,
        "method_estimates": METHODS,
        "invalidation": ["Candidate withdraws before the filing deadline"],
    }
    base.update(over)
    return base


def parse(**over: Any) -> ResearchOutput:
    return parse_research_json(json.dumps(answer(**over)))


class TestParse:
    def test_full_answer(self) -> None:
        r = parse()
        assert (r.probability_low, r.probability_high) == (0.5, 0.7)
        assert range_width(r) == pytest.approx(0.2)
        assert [m.method for m in r.method_estimates] == [
            "base_rate",
            "decomposition",
            "evidence",
        ]
        assert r.invalidation and r.normalization_notes == []

    def test_percentages_converted_everywhere(self) -> None:
        methods = [{**m, "probability": m["probability"] * 100} for m in METHODS]
        r = parse(
            probability_yes=60,
            probability_low=50,
            probability_high=70,
            method_estimates=methods,
        )
        assert r.probability_yes == pytest.approx(0.6)
        assert (r.probability_low, r.probability_high) == (
            pytest.approx(0.5),
            pytest.approx(0.7),
        )
        assert r.method_estimates[0].probability == pytest.approx(0.55)

    def test_endpoints_zero_and_one_kept(self) -> None:
        r = parse(probability_yes=0.005, probability_low=0, probability_high=1)
        assert r.probability_yes == 0.01  # only the point estimate is clamped
        assert (r.probability_low, r.probability_high) == (0.0, 1.0)

    def test_reversed_range_swapped(self) -> None:
        r = parse(probability_low=0.7, probability_high=0.5)
        assert (r.probability_low, r.probability_high) == (0.5, 0.7)
        assert any("swapped" in n for n in r.normalization_notes)

    def test_range_widened_to_contain_estimate(self) -> None:
        r = parse(probability_yes=0.8, probability_low=0.5, probability_high=0.7)
        assert (r.probability_low, r.probability_high) == (0.5, 0.8)
        assert any("widened" in n for n in r.normalization_notes)

    @pytest.mark.parametrize("low,high", [(0.4, None), (None, 0.7)])
    def test_one_ended_range_dropped(self, low: Any, high: Any) -> None:
        r = parse(probability_low=low, probability_high=high)
        assert r.probability_low is None and r.probability_high is None
        assert any("Incomplete probability range" in n for n in r.normalization_notes)

    @pytest.mark.parametrize(
        "over",
        [
            {"probability_yes": True},
            {"probability_yes": 150},
            {"probability_low": "0.4"},
            {"method_estimates": [{**METHODS[0], "probability": 101}]},
        ],
    )
    def test_invalid_numbers_rejected(self, over: dict[str, Any]) -> None:
        with pytest.raises(ValueError, match="validation"):
            parse(**over)

    def test_duplicate_method_rejected(self) -> None:
        with pytest.raises(ValueError, match="only once"):
            parse(method_estimates=[METHODS[0], METHODS[0], METHODS[2]])

    def test_provider_cannot_set_normalization_notes(self) -> None:
        assert parse(normalization_notes=["trust me"]).normalization_notes == []

    def test_json_mode_answer_in_prose(self) -> None:
        """OpenAI-compatible providers without strict mode may wrap the JSON."""
        r = parse_research_json(
            "Here you go:\n```json\n" + json.dumps(answer()) + "\n```"
        )
        assert r.probability_yes == 0.6


class TestMethodStatus:
    def test_complete_spread(self) -> None:
        ms = method_status(parse())
        assert ms.complete and ms.spread == pytest.approx(0.07)

    @pytest.mark.parametrize("n", [0, 1, 2])
    def test_missing_methods_are_not_agreement(self, n: int) -> None:
        ms = method_status(parse(method_estimates=METHODS[:n]))
        assert not ms.complete and ms.spread is None
        assert len(ms.missing) == 3 - n


def _walk(schema: Any, path: str = "$") -> list[str]:
    """Every object node that breaks strict structured-output rules."""
    bad: list[str] = []
    if isinstance(schema, dict):
        if schema.get("type") == "object":
            props = set(schema.get("properties", {}))
            if schema.get("additionalProperties") is not False:
                bad.append(f"{path}: additionalProperties")
            if set(schema.get("required", [])) != props:
                bad.append(f"{path}: required != properties")
        for k in ("minimum", "maximum", "exclusiveMinimum", "exclusiveMaximum"):
            if k in schema:
                bad.append(f"{path}: {k}")
        if schema.get("minItems", 0) > 1:
            bad.append(f"{path}: minItems > 1")
        for k, v in schema.items():
            bad += _walk(v, f"{path}.{k}")
    elif isinstance(schema, list):
        for i, v in enumerate(schema):
            bad += _walk(v, f"{path}[{i}]")
    return bad


class TestSchema:
    def test_strict_for_anthropic_and_openai(self) -> None:
        assert _walk(RESEARCH_JSON_SCHEMA) == []

    def test_schema_matches_model_fields(self) -> None:
        from pmbot.research.types import PMBOT_SET_FIELDS

        provider_fields = set(ResearchOutput.model_fields) - PMBOT_SET_FIELDS
        assert set(RESEARCH_JSON_SCHEMA["properties"]) == provider_fields

    def test_nullable_range_and_method_enum(self) -> None:
        props = RESEARCH_JSON_SCHEMA["properties"]
        assert props["probability_low"]["type"] == ["number", "null"]
        item = props["method_estimates"]["items"]
        assert item["properties"]["method"]["enum"] == [
            "base_rate",
            "decomposition",
            "evidence",
        ]


class TestPromptHasNoPrice:
    def test_subject_and_prompts_never_mention_the_price(self) -> None:
        m = make_market(best_bid=0.37, best_ask=0.39, last_trade_price=0.38)
        from pmbot.research import subject_from_market

        text = research_user_prompt(subject_from_market(m)) + RESEARCH_SYSTEM_PROMPT
        for price in ("0.37", "0.38", "0.39", "37%", "38%", "39%"):
            assert price not in text
        assert "not told the current market price" in RESEARCH_SYSTEM_PROMPT


class FakeProvider:
    name, model = "fake", "fake-1"

    def __init__(self, raw: dict[str, Any]) -> None:
        self.raw = raw

    def research(self, subject: ResearchSubject) -> ResearchOutput:
        return parse_research_json(json.dumps(self.raw))


class TestStorage:
    def test_round_trip_through_sqlite(self) -> None:
        db = create_db(":memory:")
        get_research(
            db,
            make_market(),
            provider=FakeProvider(answer(probability_low=0.7, probability_high=0.5)),
        )
        r = latest_report(db, make_market().id)
        assert r is not None and r.from_cache
        assert (r.probability_low, r.probability_high) == (0.5, 0.7)
        assert len(r.method_estimates) == 3 and r.invalidation
        assert any("swapped" in n for n in r.normalization_notes)

    def test_legacy_report_without_structured_fields(self) -> None:
        """A report cached before this change has none of the new keys in raw_json."""
        db = create_db(":memory:")
        legacy = {
            k: v
            for k, v in answer().items()
            if k
            not in {
                "probability_low",
                "probability_high",
                "method_estimates",
                "invalidation",
            }
        }
        get_research(db, make_market(), provider=FakeProvider(legacy))
        db.execute("UPDATE research_reports SET raw_json = ?", (json.dumps(legacy),))
        r = latest_report(db, make_market().id)
        assert r is not None
        assert (
            r.probability_low is None
            and r.method_estimates == []
            and r.invalidation == []
        )
        assert not method_status(r).complete


class TestAnalyzeWarnings:
    def _warnings(self, raw: dict[str, Any]) -> list[str]:
        from pmbot.commands.analyze import _structure_warnings

        db = create_db(":memory:")
        r = get_research(db, make_market(), provider=FakeProvider(raw))
        assert r is not None
        return _structure_warnings(r)

    def test_agreeing_methods_no_warning(self) -> None:
        assert self._warnings(answer()) == []

    def test_methods_disagree(self) -> None:
        methods = [
            {**METHODS[0], "probability": 0.2},
            METHODS[1],
            {**METHODS[2], "probability": 0.7},
        ]
        w = self._warnings(answer(method_estimates=methods))
        assert any("Methods disagree (50pp" in x for x in w)

    def test_spread_threshold_is_a_setting(self) -> None:
        from pmbot.utils.bot_config import set_bot_setting

        set_bot_setting("research.max_method_spread", 0.05)
        assert any("Methods disagree" in x for x in self._warnings(answer()))

    def test_missing_methods_and_range(self) -> None:
        w = self._warnings(
            answer(
                method_estimates=METHODS[:1],
                probability_low=None,
                probability_high=None,
            )
        )
        assert any("Insufficient method estimates" in x for x in w)
        assert any("No probability range" in x for x in w)
