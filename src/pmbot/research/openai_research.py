"""Research provider for OpenAI-compatible models (OpenAI, Gemini, xAI, OpenRouter,
Ollama). These have no shared server-side search tool, so we gather evidence with
Tavily first (when TAVILY_API_KEY is set) and pass it in."""

from __future__ import annotations

import json
import os
from typing import Any

from openai import OpenAI

from ..llm.providers import ResolvedProvider
from .evidence import check_evidence
from .parse import parse_research_json
from .prompt import RESEARCH_SYSTEM_PROMPT, research_user_prompt
from .types import RESEARCH_JSON_SCHEMA, ResearchOutput, ResearchSubject
from .web_search import WebResult, tavily_search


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


class OpenAiCompatibleResearchProvider:
    def __init__(self, provider: ResolvedProvider) -> None:
        self.provider = provider
        self.name: str = provider.id
        self.model = provider.model
        self.client = openai_client(provider)

    def research(self, subject: ResearchSubject) -> ResearchOutput:
        evidence: list[WebResult] = []
        if os.environ.get("TAVILY_API_KEY"):
            seen: set[str] = set()
            for q in (
                subject.question,
                f"{subject.event_title or subject.question} latest news",
            ):
                try:
                    batch = tavily_search(q, 5)
                except Exception:  # noqa: BLE001 — search is best-effort evidence
                    continue
                for r in batch:
                    if r.url not in seen:
                        seen.add(r.url)
                        evidence.append(r)
            evidence = evidence[:10]

        # Strict JSON-schema mode is an OpenAI feature; other compatible endpoints
        # get plain JSON mode and the schema in the prompt.
        strict = self.provider.id == "openai"
        suffix = (
            ""
            if strict
            else f"\n\nRespond with a JSON object matching this JSON Schema:\n{json.dumps(RESEARCH_JSON_SCHEMA)}"
        )
        response_format: Any = (
            {
                "type": "json_schema",
                "json_schema": {
                    "name": "forecast",
                    "strict": True,
                    "schema": RESEARCH_JSON_SCHEMA,
                },
            }
            if strict
            else {"type": "json_object"}
        )
        completion = self.client.chat.completions.create(
            model=self.model,
            messages=[
                {"role": "system", "content": RESEARCH_SYSTEM_PROMPT},
                {
                    "role": "user",
                    "content": f"{research_user_prompt(subject)}\n\n{_evidence_block(evidence)}{suffix}",
                },
            ],
            response_format=response_format,
        )
        text = completion.choices[0].message.content if completion.choices else ""
        return check_evidence(
            parse_research_json(text or ""), [r.url for r in evidence]
        )
