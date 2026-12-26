"""The search results, the raw answer and the model that answered are kept with
each report (roadmap v0.11.1 §8.3), and one query follows a trade end to end."""

from __future__ import annotations

import hashlib
import json
from types import SimpleNamespace as NS
from typing import Any

import pytest

from conftest import make_market
from pmbot.db import create_db
from pmbot.history import store
from pmbot.llm.providers import ResolvedProvider
from pmbot.research import (
    openai_research,
    store_research,
    subject_from_market,
    web_search,
)
from pmbot.research.anthropic_research import AnthropicResearchProvider
from pmbot.research.types import CounterItem, EvidenceItem
from pmbot.research.web_search import WebResult
from pmbot.utils.bot_config import set_bot_setting
from test_autonomy import cycle, home, markets, on, prov  # noqa: F401
from test_autonomy import db as trading_db  # noqa: F401
from test_history import output
from test_research_roles import RolesProv, research

ANSWER = {
    "probability_yes": 0.6,
    "confidence": "high",
    "evidence_grade": "A",
    "base_rate": "b",
    "summary": "s",
    "resolution_notes": "",
    "drivers": [],
    "catalysts": [],
    "sources": [
        {"title": "A", "url": "https://www.a.example/1/?utm_source=x"},
        {"title": "Z", "url": "https://z.example/9"},
    ],
    "probability_low": 0.5,
    "probability_high": 0.7,
    "method_estimates": [],
    "invalidation": [],
}


def rows(db: Any, report_id: Any) -> list[dict[str, Any]]:
    return [
        dict(r)
        for r in db.execute(
            "SELECT * FROM research_evidence WHERE report_id = ? ORDER BY id",
            (report_id,),
        )
    ]


def claude(*responses: Any) -> AnthropicResearchProvider:
    left = list(responses)

    class Stream:
        def __enter__(self) -> Any:
            return NS(get_final_message=lambda: left.pop(0))

        def __exit__(self, *a: Any) -> None: ...

    messages = NS(stream=lambda **_: Stream())
    return AnthropicResearchProvider("claude-x", NS(beta=NS(messages=messages)))  # type: ignore[arg-type]


def response(
    content: list[Any], stop: str = "end_turn", model: str = "claude-y"
) -> Any:
    return NS(stop_reason=stop, content=content, usage=None, model=model)


def search(id_: str, query: str, *results: Any) -> list[Any]:
    return [
        NS(type="server_tool_use", id=id_, name="web_search", input={"query": query}),
        NS(type="web_search_tool_result", tool_use_id=id_, content=list(results)),
    ]


def result(url: str, title: str, age: str | None = None) -> Any:
    return NS(url=url, title=title, page_age=age, encrypted_content="ZZZ")


def test_claude_results_keep_what_is_readable() -> None:
    quoted = NS(
        type="web_search_result_location", url="https://b.example/2", cited_text="said"
    )
    p = claude(
        response(
            search("t1", "q one", result("https://a.example/1", "A", "2 days ago")),
            stop="pause_turn",
        ),
        response(
            [
                *search("t2", "q two", result("https://b.example/2", "B")),
                NS(type="text", text=json.dumps(ANSWER), citations=[quoted]),
            ]
        ),
    )
    out = p.research(subject_from_market(make_market()))
    db = create_db(":memory:")
    r = store_research(db, make_market(), p, out, 0.5)
    a, b = rows(db, r.id)
    assert (a["rank"], a["url"], a["title"]) == (1, "https://a.example/1", "A")
    assert (a["query"], a["published_at"]) == ("q one", "2 days ago")
    # The page itself comes encrypted: nothing is stored in its place.
    assert a["snippet"] is None and a["content_hash"] is None and a["cited"] == 1
    assert (b["rank"], b["query"], b["snippet"]) == (2, "q two", "said")
    assert b["published_at"] is None and b["cited"] == 0 and b["retrieved_at"]
    row = db.execute("SELECT * FROM research_reports").fetchone()
    assert json.loads(row["raw_answer"]) == ANSWER
    # A fallback answered: both names are kept.
    assert (row["model"], row["served_model"]) == ("claude-x", "claude-y")
    assert "raw_answer" not in json.loads(row["raw_json"])
    (e,) = store.events(db, store.FORECAST)
    ev = e["payload"]["evidence"]
    assert (ev["cited_sources"], ev["url_in_results"]) == (2, 1)
    assert ev["url_in_results_share"] == 0.5
    assert e["payload"]["served_model"] == "claude-y"


def test_tavily_results_keep_a_short_snippet_and_the_hash_of_the_whole(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    long = "x" * 5000
    found = {
        0: [WebResult("A", "https://a.example/1", long, "2026-01-02")],
        1: [WebResult("B", "https://b.example/2", "")],
    }
    n = iter(range(2))
    monkeypatch.setenv("TAVILY_API_KEY", "k")
    monkeypatch.setattr(web_search, "tavily_search", lambda q, k, **_: found[next(n)])
    done = NS(
        choices=[NS(message=NS(content=json.dumps(ANSWER)))], usage=None, model="gpt-y"
    )
    client = NS(chat=NS(completions=NS(create=lambda **_: done)))
    monkeypatch.setattr(openai_research, "openai_client", lambda p, **_: client)
    p = openai_research.OpenAiCompatibleResearchProvider(
        ResolvedProvider(id="openai", model="gpt-x", api_key_env=None, base_url=None)  # type: ignore[call-arg]
    )
    m = make_market()
    db = create_db(":memory:")
    r = store_research(db, m, p, p.research(subject_from_market(m)), 0.5)
    a, b = rows(db, r.id)
    assert a["query"] == m.question and a["published_at"] == "2026-01-02"
    assert a["snippet"] == long[:2000]
    assert a["content_hash"] == hashlib.sha256(long.encode()).hexdigest()
    assert b["snippet"] is None and b["content_hash"] is None
    assert db.execute("SELECT served_model FROM research_reports").fetchone()[0] == (
        "gpt-y"
    )


def test_the_reviewers_results_are_kept_too() -> None:
    set_bot_setting("research.mode", "roles")
    db = create_db(":memory:")
    r = research(db, RolesProv())
    assert r.roles is not None and r.roles.adversarial is not None
    item = r.roles.adversarial.items[0]
    assert item.url_in_results is True
    assert any(e["cited"] and e["url"] == item.source_url for e in rows(db, r.id))
    runs = {x.role: x for x in r.roles.runs}
    raw = db.execute("SELECT raw_answer FROM research_reports").fetchone()[0]
    assert set(json.loads(raw)) == set(runs)
    assert "poll moved" in json.loads(raw)["adversarial"]
    assert runs["adversarial"].served_model == "fake-served"


def test_an_older_report_with_the_old_label_still_loads() -> None:
    old = {
        "kind": "counter_evidence",
        "strength": "weak",
        "detail": "d",
        "source_url": "https://a.example",
        "source_verified": True,
    }
    assert CounterItem.model_validate(old).url_in_results is True


def test_one_query_follows_a_trade_from_forecast_to_settlement(
    trading_db: Any, prov: Any, monkeypatch: pytest.MonkeyPatch  # noqa: F811
) -> None:
    from pmbot.trading.ledger import settle_position

    prov.out = output(
        evidence=[EvidenceItem(url="https://a.example/1", title="A", query="q")]
    )
    on()
    markets(monkeypatch, make_market())
    cycle(trading_db)
    pid = trading_db.execute("SELECT id FROM positions").fetchone()[0]
    settle_position(trading_db, pid, 1.0)
    (got,) = trading_db.execute(
        """SELECT r.model_prob, e.url, json_extract(a.payload, '$.kelly.shares') sized,
                  d.status, o.status ordered, f.shares filled, p.status position, s.payout_yes
           FROM settlements s
           JOIN positions p ON p.id = s.position_id
           JOIN fills f ON f.position_id = p.id
           JOIN orders o ON o.id = f.order_ref
           JOIN autonomy_decisions d ON d.order_ref = o.id
           JOIN audit_log a ON a.id = d.decision_event_id AND a.type = 'DECISION'
           JOIN research_reports r ON r.id = o.report_id AND r.id = d.report_id
           JOIN research_evidence e ON e.report_id = r.id"""
    ).fetchall()
    assert got["model_prob"] == 0.6 and got["url"] == "https://a.example/1"
    assert (got["status"], got["ordered"]) == ("filled", "filled")
    assert got["sized"] == got["filled"] > 0 and got["payout_yes"] == 1.0
