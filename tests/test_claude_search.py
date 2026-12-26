"""Research searches with Claude's own web search tool and nothing else."""

from __future__ import annotations

import json
from types import SimpleNamespace as NS
from typing import Any

import pytest

from conftest import make_market
from pmbot.agent.agent import OpenAiAgent
from pmbot.agent.tools import AGENT_TOOLS
from pmbot.llm.providers import ResolvedProvider
from pmbot.research import anthropic_research as ar
from pmbot.research import subject_from_market
from pmbot.research.anthropic_research import AnthropicResearchProvider
from pmbot.research.openai_research import OpenAiCompatibleResearchProvider
from pmbot.research.roles import worst_case
from pmbot.utils.bot_config import DEFAULT_SETTINGS, config_problem
from pmbot.utils.paths import app_path
from test_evidence_rows import ANSWER, response

SUBJECT = subject_from_market(make_market(question="Will it rain?", event_title="Rain"))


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


def test_the_search_leaves_out_sites_with_the_crowds_price() -> None:
    p, sent = claude(answer())
    p.research(SUBJECT)
    (tool,) = sent[0]["tools"]
    assert tool["name"] == "web_search" and tool["max_uses"] == 8
    assert {"polymarket.com", "kalshi.com", "betfair.com"} <= set(
        tool["blocked_domains"]
    )
    assert worst_case(p, "single").web_searches == 8


def test_haiku_sends_no_refusal_fallback() -> None:
    p, sent = claude(answer())
    p.research(SUBJECT)
    q, sent2 = claude(answer(), model="claude-sonnet-5-6")
    q.research(SUBJECT)
    assert "fallbacks" not in sent[0] and sent2[0]["fallbacks"] == "default"


def openai_like(monkeypatch: pytest.MonkeyPatch) -> tuple[Any, list[Any]]:
    monkeypatch.setenv("TAVILY_API_KEY", "left over")
    p = OpenAiCompatibleResearchProvider(
        ResolvedProvider("ollama", "m", None, "http://x")
    )
    sent: list[Any] = []

    def create(**kw: Any) -> Any:
        sent.append(kw)
        return NS(choices=[NS(message=NS(content=json.dumps(ANSWER)))])

    p.client = NS(chat=NS(completions=NS(create=create)))  # type: ignore[assignment]
    return p, sent


def test_other_models_answer_without_a_search(monkeypatch: pytest.MonkeyPatch) -> None:
    p, sent = openai_like(monkeypatch)
    out = p.research(SUBJECT)
    assert "No web search results are available" in sent[0]["messages"][1]["content"]
    assert out.evidence_grade == "C" and out.evidence_mode == "none"
    assert out.usage and out.usage["web_searches"] == 0
    assert worst_case(p, "roles").web_searches == 0


def test_the_agent_offers_other_models_no_search(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("TAVILY_API_KEY", "left over")
    a = OpenAiAgent(ResolvedProvider("ollama", "m", None, "http://x"), NS())  # type: ignore[arg-type]
    names = {t.name for t in a.tools}
    assert "web_search" not in {t.name for t in AGENT_TOOLS}
    assert "web_fetch" in names


def test_settings_left_over_from_tavily_are_ignored() -> None:
    assert not [k for k in DEFAULT_SETTINGS if "tavily" in k or k == "research.search"]
    path = app_path("config.json")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text('{"research.search": "tavily", "research.tavily_depth": "basic"}')
    assert config_problem() is None


def test_a_change_to_the_search_starts_a_new_epoch(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from pmbot.autonomy.epochs import epoch_values
    from pmbot.history import versions

    before = epoch_values()["search_hash"]
    monkeypatch.setattr(ar, "CROWD_SITES", ("other.example",))
    versions.search_hash.cache_clear()
    assert epoch_values()["search_hash"] != before
    versions.search_hash.cache_clear()
