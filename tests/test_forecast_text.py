"""The market's own text, as the researcher was given it, is kept with the
forecast (docs/roadmap/pre-p3-changes.md §6)."""

from __future__ import annotations

from datetime import datetime
from typing import Any

import pytest

from conftest import make_market
from pmbot.db import create_db
from pmbot.history import store
from pmbot.research import store_research, subject_from_market
from pmbot.research.prompt import research_user_prompt
from pmbot.research.types import ResearchSubject
from test_tavily_search import answer, claude, openai_like

MARKET = make_market(
    question="Will it rain?",
    event_title="Rain",
    description="Resolves YES if the airport records rain.\n\nEdge cases: none.",
    group_item_title="Monday",
    resolution_source="https://weather.example",
)


def rebuilt(payload: dict[str, Any]) -> str:
    text = dict(payload["market_text"])
    today = datetime.fromisoformat(text.pop("today"))
    return research_user_prompt(ResearchSubject(market_id="", **text), today)


@pytest.mark.parametrize("kind", ["claude", "openai"])
def test_the_prompt_can_be_built_again(
    kind: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    subject, db = subject_from_market(MARKET), create_db(":memory:")
    monkeypatch.delenv("TAVILY_API_KEY", raising=False)
    if kind == "claude":
        p, sent = claude(answer())
        out = p.research(subject)
        prompt = sent[0]["messages"][0]["content"]
    else:
        import json
        from types import SimpleNamespace as NS

        from test_evidence_rows import ANSWER

        p, asked = openai_like(), []

        def create(**kw: Any) -> Any:
            asked.append(kw["messages"][1]["content"])
            return NS(choices=[NS(message=NS(content=json.dumps(ANSWER)))])

        p.client = NS(chat=NS(completions=NS(create=create)))  # type: ignore[assignment]
        out = p.research(subject)
        prompt = asked[0]
    store_research(db, MARKET, p, out, 0.5)
    (event,) = store.events(db, store.FORECAST)
    text = rebuilt(event["payload"])
    assert prompt.startswith(text) and "airport records rain" in text


def test_the_date_is_the_one_in_the_prompt_not_the_one_of_storing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    p, _ = claude(answer())
    out = p.research(subject_from_market(MARKET))
    out = out.model_copy(update={"asked_on": "2026-01-31"})  # stored after midnight
    db = create_db(":memory:")
    store_research(db, MARKET, p, out, 0.5)
    (event,) = store.events(db, store.FORECAST)
    assert event["payload"]["market_text"]["today"] == "2026-01-31"
