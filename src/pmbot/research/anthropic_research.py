"""Research provider on Claude via the official Anthropic SDK.

- Anthropic's server-side web search tool does the searching (no extra key, but
  paid per search). With research.search = tavily, pmbot searches with Tavily first
  and puts the results in the prompt instead.
- Adaptive thinking; depth is controlled with output_config.effort.
- Structured output constrains the final answer to the JSON schema given.
- A response whose output never matched the schema (stop_reason
  schema_enforcement_failed, Claude Opus/Sonnet 5.6) is discarded and the request
  sent again once.
- Server-side refusal fallbacks (`fallbacks="default"`) re-run a declined request
  on a fallback model inside the same call. Claude Haiku has none.
"""

from __future__ import annotations

import os
from datetime import UTC, datetime
from typing import Any

import anthropic

from ..db import now_sec
from ..utils.bot_config import str_setting
from .account import ResearchBlocked
from .busy import Patience
from .evidence import research_output
from .prompt import RESEARCH_SYSTEM_PROMPT, evidence_block, research_user_prompt
from .types import (
    RESEARCH_JSON_SCHEMA,
    EvidenceItem,
    JsonCall,
    ResearchOutput,
    ResearchSubject,
    Usage,
)
from .web_search import RESEARCH_QUERIES, as_evidence, gather, research_queries

EFFORTS = ("low", "medium", "high", "xhigh", "max")
MAX_CONTINUATIONS = 4
RESEARCH_MAX_SEARCHES = 8


def web_evidence(content: Any) -> list[EvidenceItem]:
    """The server-side web_search results of one response (blocks of type
    web_search_tool_result whose content is a list of results; an error result
    has none), each with the query that found it."""
    queries: dict[Any, Any] = {}
    out: list[EvidenceItem] = []
    for b in content or ():
        kind = getattr(b, "type", None)
        if kind == "server_tool_use":
            given = getattr(b, "input", None)
            queries[getattr(b, "id", None)] = (
                given.get("query") if isinstance(given, dict) else None
            )
        if kind != "web_search_tool_result":
            continue
        items = getattr(b, "content", None)
        query = queries.get(getattr(b, "tool_use_id", None))
        for i in items if isinstance(items, list) else ():
            if url := getattr(i, "url", None):
                out.append(
                    EvidenceItem(
                        url=str(url),
                        title=_text(getattr(i, "title", None)),
                        query=_text(query),
                        published_at=_text(getattr(i, "page_age", None)),
                        retrieved_at=now_sec(),
                    )
                )
    return out


def add_quotes(evidence: list[EvidenceItem], content: Any) -> None:
    """The passages the answer cites, the only readable page text there is."""
    quotes: dict[str, list[str]] = {}
    for b in content or ():
        for q in getattr(b, "citations", None) or ():
            url, said = getattr(q, "url", None), _text(getattr(q, "cited_text", None))
            if url and said and said not in quotes.setdefault(str(url), []):
                quotes[str(url)].append(said)
    for e in evidence:
        if e.url in quotes:
            e.text = "\n".join(quotes[e.url])


def _text(v: Any) -> str | None:
    return v if isinstance(v, str) and v else None


def _int(v: Any) -> int | None:
    return v if isinstance(v, int) and not isinstance(v, bool) else None


def response_usage(response: Any) -> Usage:
    """One response's usage: one call, its web_search requests and tokens
    (missing numbers stay unknown rather than zero)."""
    u = getattr(response, "usage", None)
    stu = getattr(u, "server_tool_use", None)
    return Usage(
        llm_calls=1,
        web_searches=_int(getattr(stu, "web_search_requests", None)) or 0,
        input_tokens=_int(getattr(u, "input_tokens", None)),
        output_tokens=_int(getattr(u, "output_tokens", None)),
    )


def research_effort() -> str:
    e = str_setting("research.effort")
    return e if e in EFFORTS else "high"


def uses_tavily() -> bool:
    return str_setting("research.search") == "tavily"


def _need_tavily_key() -> None:
    if not os.environ.get("TAVILY_API_KEY"):
        raise ResearchBlocked(
            "research.search is tavily but TAVILY_API_KEY is not set (~/.polymarket-bot/.env)"
        )


class AnthropicResearchProvider:
    name = "anthropic"

    def __init__(self, model: str, client: anthropic.Anthropic | None = None) -> None:
        self.model = model
        self.client = client or anthropic.Anthropic(max_retries=0)  # Patience retries
        self.patience = Patience()

    def preflight(self) -> None:
        """A free check that the credentials work and the model exists, before a
        scan starts research (an account error raises; see research.account)."""
        if uses_tavily():
            _need_tavily_key()
        self.patience.call(lambda: self.client.models.retrieve(self.model))

    def worst_case(self, max_searches: int) -> Usage:
        """The most one call_json can use: server tools can pause the turn, and
        each continuation is another call. Without that tool there is no pause,
        but an answer that missed the schema is asked for once more."""
        if max_searches and uses_tavily():
            return Usage(llm_calls=2, web_searches=max_searches)
        return Usage(
            llm_calls=1 + MAX_CONTINUATIONS if max_searches else 1,
            web_searches=max_searches,
        )

    def call_json(
        self,
        system: str,
        user: str,
        schema: dict[str, Any],
        *,
        search_queries: list[str] | None = None,
        slugs: tuple[str, ...] = (),
        max_searches: int = 0,
    ) -> JsonCall:
        """One structured answer. With max_searches > 0 the server-side web search
        tool is available; with research.search = tavily the first max_searches
        search_queries are searched before the call instead."""
        self.patience.check()
        results: list[EvidenceItem] = []  # what the searches returned
        cuts: dict[str, int] | None = None
        usage = Usage()
        if max_searches and uses_tavily():
            _need_tavily_key()
            found, ran, cuts = gather((search_queries or [])[:max_searches], slugs)
            results = as_evidence(found)
            usage = Usage(web_searches=ran)
            user += f"\n\n{evidence_block(found)}"
            max_searches = 0
        messages: list[dict[str, Any]] = [{"role": "user", "content": user}]
        schema_retried = False
        # No tools at all without search (rather than an empty list).
        extra: dict[str, Any] = (
            {
                "tools": [
                    {
                        "type": "web_search_20260318",
                        "name": "web_search",
                        "max_uses": max_searches,
                    }
                ]
            }
            if max_searches
            else {}
        )
        if not self.model.startswith("claude-haiku"):
            extra |= {
                "betas": ["server-side-fallback-2026-07-01"],
                "fallbacks": "default",
            }

        def send() -> Any:
            with self.client.beta.messages.stream(
                model=self.model,
                max_tokens=32000,
                system=system,
                thinking={"type": "adaptive"},
                output_config={"effort": research_effort(), "format": {"type": "json_schema", "schema": schema}},  # type: ignore[arg-type]
                messages=messages,  # type: ignore[arg-type]
                **extra,
            ) as stream:
                return stream.get_final_message()

        for _ in range(MAX_CONTINUATIONS + 1):
            response, waited = self.patience.call(send)
            usage = usage.add(response_usage(response)).add(waited)

            if response.stop_reason == "refusal":
                category = (
                    getattr(response.stop_details, "category", None) or "unspecified"
                )
                raise RuntimeError(
                    f"Research declined by the model (category: {category})."
                )
            # Server tool loop hit its iteration cap: append the turn unchanged and resume.
            if response.stop_reason == "pause_turn":
                results.extend(web_evidence(response.content))
                messages.append({"role": "assistant", "content": response.content})
                continue
            # The output never matched the schema: discard it (its search results
            # too: the resent request does not see them) and send it again, once.
            # Each resend is one more call, within MAX_CONTINUATIONS.
            if response.stop_reason == "schema_enforcement_failed":
                if schema_retried:
                    raise RuntimeError(
                        "Research output did not match the schema twice (schema_enforcement_failed)."
                    )
                schema_retried = True
                continue
            if response.stop_reason == "max_tokens":
                raise RuntimeError(
                    "Research response was cut off (max_tokens). Try a lower research.effort."
                )
            text = "".join(b.text for b in response.content if b.type == "text")
            results.extend(web_evidence(response.content))
            add_quotes(results, response.content)
            return JsonCall(
                text, results, usage, _text(getattr(response, "model", None)), cuts
            )
        raise RuntimeError("Research did not finish after several continuations.")

    def research_worst_case(self) -> Usage:
        return self.worst_case(
            RESEARCH_QUERIES if uses_tavily() else RESEARCH_MAX_SEARCHES
        )

    def research(self, subject: ResearchSubject) -> ResearchOutput:
        today = datetime.now(UTC)
        call = self.call_json(
            RESEARCH_SYSTEM_PROMPT,
            research_user_prompt(subject, today),
            RESEARCH_JSON_SCHEMA,
            search_queries=research_queries(subject),
            slugs=subject.slugs,
            max_searches=(RESEARCH_QUERIES if uses_tavily() else RESEARCH_MAX_SEARCHES),
        )
        return research_output(call, today)
