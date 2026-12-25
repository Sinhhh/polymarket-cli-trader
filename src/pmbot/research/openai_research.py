"""Research provider for OpenAI-compatible models (OpenAI, Gemini, xAI, OpenRouter,
Ollama). These have no shared server-side search tool, so we gather evidence with
Tavily first (when TAVILY_API_KEY is set) and pass it in."""

from __future__ import annotations

import json
import os
from typing import Any

from openai import OpenAI

from ..db import now_sec
from ..llm.providers import ResolvedProvider
from .evidence import research_output
from .prompt import RESEARCH_SYSTEM_PROMPT, research_user_prompt
from .types import (
    RESEARCH_JSON_SCHEMA,
    EvidenceItem,
    JsonCall,
    ResearchOutput,
    ResearchSubject,
    Usage,
)
from .web_search import WebResult, tavily_search

RESULTS_PER_QUERY = 5
MAX_RESULTS = 10


def openai_client(p: ResolvedProvider) -> OpenAI:
    api_key = os.environ.get(p.api_key_env) if p.api_key_env else "ollama"
    return (
        OpenAI(api_key=api_key, base_url=p.base_url)
        if p.base_url
        else OpenAI(api_key=api_key)
    )


def _evidence_block(results: list[WebResult]) -> str:
    if not results:
        return "No web search results are available; rely on your own knowledge and grade evidence accordingly."
    parts = ["Web search results gathered for you (cite by URL):"]
    for i, r in enumerate(results, 1):
        date = f" ({r.published_date})" if r.published_date else ""
        parts.append(f"[{i}] {r.title} — {r.url}{date}\n{r.content[:1200]}")
    return "\n\n".join(parts)


def research_queries(subject: ResearchSubject) -> list[str]:
    return [subject.question, f"{subject.event_title or subject.question} latest news"]


class OpenAiCompatibleResearchProvider:
    def __init__(self, provider: ResolvedProvider) -> None:
        self.provider = provider
        self.name: str = provider.id
        self.model = provider.model
        self.client = openai_client(provider)

    def _searching(self) -> bool:
        return bool(os.environ.get("TAVILY_API_KEY"))

    def worst_case(self, max_searches: int) -> Usage:
        return Usage(llm_calls=1, web_searches=max_searches if self._searching() else 0)

    def _search(self, queries: list[str]) -> tuple[list[WebResult], int]:
        """Tavily results for the queries (deduplicated), and how many queries ran."""
        if not self._searching():
            return [], 0
        evidence: list[WebResult] = []
        seen: set[str] = set()
        ran = 0
        for q in queries:
            ran += 1
            try:
                batch = tavily_search(q, RESULTS_PER_QUERY)
            except Exception:  # noqa: BLE001 — search is best-effort evidence
                continue
            for r in batch:
                if r.url not in seen:
                    seen.add(r.url)
                    r.query, r.retrieved_at = q, now_sec()
                    evidence.append(r)
        return evidence[:MAX_RESULTS], ran

    def call_json(
        self,
        system: str,
        user: str,
        schema: dict[str, Any],
        *,
        search_queries: list[str] | None = None,
        max_searches: int = 0,
    ) -> JsonCall:
        """One structured answer. With max_searches > 0 and TAVILY_API_KEY set, the
        first max_searches queries are searched and the results put in the prompt."""
        evidence: list[WebResult] = []
        ran = 0
        if max_searches and search_queries is not None:
            evidence, ran = self._search(search_queries[:max_searches])
        # Strict JSON-schema mode is an OpenAI feature; other compatible endpoints
        # get plain JSON mode and the schema in the prompt.
        strict = self.provider.id == "openai"
        suffix = (
            ""
            if strict
            else f"\n\nRespond with a JSON object matching this JSON Schema:\n{json.dumps(schema)}"
        )
        response_format: Any = (
            {
                "type": "json_schema",
                "json_schema": {"name": "answer", "strict": True, "schema": schema},
            }
            if strict
            else {"type": "json_object"}
        )
        content = user
        if max_searches:
            content += f"\n\n{_evidence_block(evidence)}"
        completion = self.client.chat.completions.create(
            model=self.model,
            messages=[
                {"role": "system", "content": system},
                {"role": "user", "content": content + suffix},
            ],
            response_format=response_format,
        )
        text = completion.choices[0].message.content if completion.choices else ""
        u = getattr(completion, "usage", None)
        pt, ct = getattr(u, "prompt_tokens", None), getattr(
            u, "completion_tokens", None
        )
        usage = Usage(
            llm_calls=1,
            web_searches=ran,
            input_tokens=pt if isinstance(pt, int) else None,
            output_tokens=ct if isinstance(ct, int) else None,
        )
        served = getattr(completion, "model", None)
        return JsonCall(
            text or "",
            [
                EvidenceItem(
                    url=r.url,
                    title=r.title,
                    query=r.query,
                    published_at=r.published_date,
                    retrieved_at=r.retrieved_at,
                    text=r.content or None,
                )
                for r in evidence
            ],
            usage,
            served if isinstance(served, str) else None,
        )

    def research_worst_case(self) -> Usage:
        return self.worst_case(2)

    def research(self, subject: ResearchSubject) -> ResearchOutput:
        call = self.call_json(
            RESEARCH_SYSTEM_PROMPT,
            research_user_prompt(subject),
            RESEARCH_JSON_SCHEMA,
            search_queries=research_queries(subject),
            max_searches=2,
        )
        return research_output(call)
