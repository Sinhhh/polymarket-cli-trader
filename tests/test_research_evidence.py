"""Research evidence is checked in Python, not taken from the model's own grade
(review 3.8): whether web results existed, which cited sources were among them,
and a grade above C needs both."""

from __future__ import annotations

import json
from types import SimpleNamespace as NS
from typing import Any

import pytest

from conftest import make_market
from pmbot.db import create_db
from pmbot.research import latest_report, store_research
from pmbot.research.anthropic_research import web_evidence
from pmbot.research.evidence import check_evidence, normalize_url
from pmbot.research.parse import parse_research_json
from test_history import Prov, output

SRC = [{"title": "Reuters", "url": "https://www.reuters.com/world/x/"}]


def out(grade: str = "B", sources: list[dict[str, str]] | None = None) -> Any:
    return output(evidence_grade=grade, sources=SRC if sources is None else sources)


def test_no_web_results_caps_a_b_grade_at_c() -> None:
    r = check_evidence(out("B"), [])
    assert r.evidence_mode == "none" and r.web_results == 0
    assert r.evidence_grade == "C" and r.evidence_grade_reported == "B"
    assert any(
        "capped at C" in n and "no web search" in n for n in r.normalization_notes
    )


def test_a_cited_source_among_the_results_keeps_the_grade() -> None:
    r = check_evidence(
        out("A"), ["https://reuters.com/world/x?utm_source=feed", "https://b.example/"]
    )
    assert (
        r.evidence_mode == "web"
        and r.evidence_grade == "A"
        and r.unverified_sources == []
    )


def test_sources_none_of_which_were_found_cap_the_grade() -> None:
    r = check_evidence(out("A"), ["https://other.example/a"])
    assert r.evidence_grade == "C"
    assert r.unverified_sources == ["https://www.reuters.com/world/x/"]


def test_one_verified_source_is_enough_but_the_rest_are_listed() -> None:
    srcs = SRC + [{"title": "Blog", "url": "https://made-up.example/post"}]
    r = check_evidence(out("B", srcs), ["https://reuters.com/world/x"])
    assert r.evidence_grade == "B" and r.unverified_sources == [
        "https://made-up.example/post"
    ]
    assert any("not among the search results" in n for n in r.normalization_notes)


@pytest.mark.parametrize("grade", ["C", "D"])
def test_low_grades_are_left_alone(grade: str) -> None:
    assert check_evidence(out(grade), []).evidence_grade == grade


def test_normalize_url() -> None:
    assert (
        normalize_url("HTTPS://WWW.Example.com/a/?utm_medium=x&id=3#top")
        == "example.com/a?id=3"
    )


def test_the_model_cannot_set_the_evidence_fields_itself() -> None:
    raw = out("A").model_dump()
    raw.update(
        evidence_mode="web",
        web_results=9,
        evidence_grade_reported="A",
        unverified_sources=[],
    )
    r = parse_research_json(json.dumps(raw))
    assert (
        r.evidence_mode is None
        and r.web_results is None
        and r.evidence_grade_reported is None
    )


def test_the_evidence_record_survives_the_cache() -> None:
    db = create_db(":memory:")
    m = make_market()
    store_research(db, m, Prov(), check_evidence(out("B"), []), 0.5)
    r = latest_report(db, m.id)
    assert r is not None
    assert (
        r.evidence_mode == "none"
        and r.evidence_grade == "C"
        and r.evidence_grade_reported == "B"
    )


def test_anthropic_web_search_result_urls() -> None:
    content = [
        NS(type="server_tool_use"),
        NS(
            type="web_search_tool_result",
            content=[NS(url="https://a.example/1"), NS(url="https://b.example/2")],
        ),
        NS(
            type="web_search_tool_result", content=NS(error_code="unavailable")
        ),  # an error result
        NS(type="text", text="{}"),
    ]
    assert [e.url for e in web_evidence(content)] == [
        "https://a.example/1",
        "https://b.example/2",
    ]
