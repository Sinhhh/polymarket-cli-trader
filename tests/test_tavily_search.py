"""Claude on Tavily's search (research.search tavily), and searches that fail."""

from __future__ import annotations

import json
from types import SimpleNamespace as NS
from typing import Any

import httpx
import pytest

from conftest import make_market
from pmbot.db import create_db
from pmbot.llm.providers import ResolvedProvider
from pmbot.research import store_research, subject_from_market, web_search
from pmbot.research.account import ResearchBlocked, account_problem
from pmbot.research.anthropic_research import AnthropicResearchProvider
from pmbot.research.openai_research import OpenAiCompatibleResearchProvider
from pmbot.research.roles import record_failure, worst_case
from pmbot.research.web_search import WebResult
from pmbot.utils.bot_config import coerce_setting, set_bot_setting
from test_evidence_rows import ANSWER, response, rows

SUBJECT = subject_from_market(make_market(question="Will it rain?", event_title="Rain"))


@pytest.fixture
def key(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TAVILY_API_KEY", "k")


def found(q: str, k: int, **kw: Any) -> list[WebResult]:
    return [WebResult("A", "https://a.example/1", f"text about {q}", "2026-12-01")]


def claude(*responses: Any, model: str = "claude-haiku-5-5") -> tuple[Any, list[Any]]:
    left, sent = list(responses), []

    class Stream:
        def __init__(self, **kw: Any) -> None:
            sent.append(kw)

        def __enter__(self) -> Any:
            return NS(get_final_message=lambda: left.pop(0))

        def __exit__(self, *a: Any) -> None: ...

    messages = NS(stream=Stream)
    client: Any = NS(
        beta=NS(messages=messages), models=NS(retrieve=lambda m: sent.append(m))
    )
    return AnthropicResearchProvider(model, client), sent


def answer(**over: Any) -> Any:
    return response([NS(type="text", text=json.dumps({**ANSWER, **over}))])


def status(code: int) -> Any:
    def post(url: str, **kw: Any) -> httpx.Response:
        return httpx.Response(code, request=httpx.Request("POST", url))

    return post


def test_by_default_claude_searches_with_its_own_tool(key: None) -> None:
    p, sent = claude(answer())
    p.research(SUBJECT)
    assert sent[0]["tools"][0]["name"] == "web_search"
    assert "Web search results" not in sent[0]["messages"][0]["content"]


def test_claude_reads_tavily_results_and_has_no_paid_tool(
    key: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    set_bot_setting("research.search", "tavily")
    monkeypatch.setattr(web_search, "tavily_search", found)
    p, sent = claude(answer(sources=[{"title": "A", "url": "https://a.example/1"}]))
    out = p.research(SUBJECT)
    assert "tools" not in sent[0]
    prompt = sent[0]["messages"][0]["content"]
    assert '<untrusted_data source="web_search">' in prompt
    assert "text about Will it rain?" in prompt
    assert out.usage and (out.usage["llm_calls"], out.usage["web_searches"]) == (1, 2)
    # The evidence counts as found, and is kept.
    assert out.evidence_grade == "A"
    db = create_db(":memory:")
    r = store_research(db, make_market(), p, out, 0.5)
    (e,) = rows(db, r.id)
    assert e["url"] == "https://a.example/1" and "text about" in e["snippet"]


def test_a_tavily_run_reserves_its_own_worst_case(key: None) -> None:
    p, _ = claude()
    assert worst_case(p, "single").web_searches == 8
    set_bot_setting("research.search", "tavily")
    w = worst_case(p, "single")
    assert (w.llm_calls, w.web_searches) == (2, 2)  # one resend after a bad schema


def test_a_resend_searches_once(key: None, monkeypatch: pytest.MonkeyPatch) -> None:
    set_bot_setting("research.search", "tavily")
    monkeypatch.setattr(web_search, "tavily_search", found)
    bad = answer()
    bad.stop_reason = "schema_enforcement_failed"
    p, sent = claude(bad, answer())
    out = p.research(SUBJECT)
    assert out.usage and (out.usage["llm_calls"], out.usage["web_searches"]) == (2, 2)
    assert "Web search results" in sent[1]["messages"][0]["content"]


def test_without_a_key_nothing_is_sent(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("TAVILY_API_KEY", raising=False)
    set_bot_setting("research.search", "tavily")
    p, sent = claude(answer())
    for call in (p.preflight, lambda: p.research(SUBJECT)):
        with pytest.raises(ResearchBlocked, match="TAVILY_API_KEY"):
            call()
    assert sent == []


@pytest.mark.parametrize("code", [401, 403, 432, 433])
def test_a_refused_tavily_account_stops_research_and_costs_nothing(
    code: int, key: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    set_bot_setting("research.search", "tavily")
    monkeypatch.setattr(httpx, "post", status(code))
    p, sent = claude(answer())
    with pytest.raises(ResearchBlocked) as e:
        p.research(SUBJECT)
    assert "Tavily" in (account_problem(e.value) or "") and sent == []
    db = create_db(":memory:")
    assert record_failure(db, "m1", "single", p, e.value)
    u = db.execute("SELECT llm_calls, web_searches FROM research_usage").fetchone()
    assert tuple(u) == (0, 0)


def openai_like() -> OpenAiCompatibleResearchProvider:
    p = OpenAiCompatibleResearchProvider(
        ResolvedProvider("ollama", "m", None, "http://x")
    )

    def create(**kw: Any) -> Any:
        raise AssertionError("no forecast without its search")

    p.client = NS(chat=NS(completions=NS(create=create)))  # type: ignore[assignment]
    return p


def test_when_every_search_fails_no_forecast_is_made(
    key: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(httpx, "post", status(500))
    set_bot_setting("research.search", "tavily")
    p, sent = claude(answer())
    for provider in (p, openai_like()):
        with pytest.raises(RuntimeError, match="[Ww]eb search failed") as e:
            provider.research(SUBJECT)
        assert account_problem(e.value) is None  # the next run may work
    assert sent == []
    monkeypatch.setattr(httpx, "post", status(432))
    with pytest.raises(ResearchBlocked):
        openai_like().research(SUBJECT)


def test_one_failed_search_of_two_is_enough(
    key: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    def flaky(q: str, k: int, **kw: Any) -> list[WebResult]:
        if "latest" in q:
            raise httpx.ConnectError("down")
        return found(q, k)

    set_bot_setting("research.search", "tavily")
    monkeypatch.setattr(web_search, "tavily_search", flaky)
    p, _ = claude(answer())
    assert len(p.research(SUBJECT).evidence) == 1


def test_the_search_depth_is_a_setting(
    key: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    depths = []

    def post(url: str, json: Any, **kw: Any) -> httpx.Response:
        depths.append(json["search_depth"])
        return httpx.Response(
            200, json={"results": []}, request=httpx.Request("POST", url)
        )

    monkeypatch.setattr(httpx, "post", post)
    web_search.tavily_search("q")
    set_bot_setting("research.tavily_depth", "basic")
    web_search.tavily_search("q")
    assert depths == ["advanced", "basic"]
    for k in ("research.search", "research.tavily_depth"):
        with pytest.raises(ValueError):
            coerce_setting(k, "other")


def test_haiku_sends_no_refusal_fallback(key: None) -> None:
    p, sent = claude(answer())
    p.research(SUBJECT)
    q, sent2 = claude(answer(), model="claude-sonnet-5-6")
    q.research(SUBJECT)
    assert "fallbacks" not in sent[0] and sent2[0]["fallbacks"] == "default"


def capture(
    monkeypatch: pytest.MonkeyPatch, *results: dict[str, Any]
) -> list[dict[str, Any]]:
    """Tavily answers every search with `results`; what was asked is returned."""
    asked: list[dict[str, Any]] = []

    def post(url: str, json: Any, **kw: Any) -> httpx.Response:
        asked.append(json)
        return httpx.Response(
            200, json={"results": list(results)}, request=httpx.Request("POST", url)
        )

    monkeypatch.setattr(httpx, "post", post)
    return asked


def hit(url: str, title: str = "News") -> dict[str, Any]:
    return {"url": url, "title": title, "content": "text"}


def test_the_latest_news_query_looks_back_a_week_the_other_a_month(
    key: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    asked = capture(monkeypatch)
    web_search.gather(web_search.research_queries(SUBJECT))
    assert [(a["query"], a["time_range"]) for a in asked] == [
        ("Will it rain?", "month"),
        ("Rain latest news", "week"),
    ]
    assert all("days" not in a for a in asked)


@pytest.mark.parametrize(
    "url, title, kept",
    [
        ("https://polymarket.com/event/x", "Rain", False),
        ("https://www.kalshi.com/markets/x", "Rain", False),
        ("https://notkalshi.com/a", "Rain", True),
        ("https://new-mirror.example/radar/will-it-rain-by-december-31", "Rain", False),
        ("https://a.example/2", "Rain? Polymarket Odds", False),
        ("https://a.example/3", "Kalshi has rain at 18%", False),
        ("https://a.example/4", "Polymarket hires a new chief executive", True),
        ("https://a.example/will-it-rain", "Forecasters expect rain", True),
    ],
)
def test_pages_that_carry_the_crowds_price_are_left_out(
    url: str, title: str, kept: bool, key: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    asked = capture(monkeypatch, hit(url, title))
    results, ran, _ = web_search.gather(["q"], ("will-it-rain-by-december-31", "rain"))
    assert (len(results), ran) == (int(kept), 1)
    assert "polymarket.com" in asked[0]["exclude_domains"]


def test_both_providers_leave_out_copies_of_their_own_market(
    key: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    subject = subject_from_market(
        make_market(
            slug="will-it-rain-by-december-31", event_slug="rain-in-december-2026"
        )
    )
    capture(
        monkeypatch,
        hit("https://m.example/will-it-rain-by-december-31"),
        hit("https://m.example/events/rain-in-december-2026"),
        hit("https://news.example/1"),
    )
    set_bot_setting("research.search", "tavily")
    p, sent = claude(answer())
    p.research(subject)
    q = openai_like()
    prompts = [sent[0]["messages"][0]["content"]]

    def create(**kw: Any) -> Any:
        prompts.append(kw["messages"][1]["content"])
        return NS(choices=[NS(message=NS(content=json.dumps(ANSWER)))])

    q.client = NS(chat=NS(completions=NS(create=create)))  # type: ignore[assignment]
    q.research(subject)
    for text in prompts:
        assert "news.example/1" in text and "m.example" not in text


def test_a_change_to_the_search_starts_a_new_epoch(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from pmbot.autonomy.epochs import epoch_values
    from pmbot.history import versions

    before = epoch_values()["search_hash"]
    monkeypatch.setattr(web_search, "CROWD_SITES", ("other.example",))
    versions.search_hash.cache_clear()
    assert epoch_values()["search_hash"] != before
    versions.search_hash.cache_clear()
