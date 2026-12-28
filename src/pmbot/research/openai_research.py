"""Research provider for OpenAI-compatible models (OpenAI, Gemini, xAI, Ollama). These have no shared server-side search tool, so we gather evidence with
Tavily first (when TAVILY_API_KEY is set) and pass it in."""

from __future__ import annotations

import json
import os
from datetime import UTC, datetime
from typing import Any

from openai import DEFAULT_MAX_RETRIES, OpenAI

from ..llm.providers import ResolvedProvider
from .busy import Patience
from .evidence import research_output
from .prompt import RESEARCH_SYSTEM_PROMPT, evidence_block, research_user_prompt
from .types import (
    RESEARCH_JSON_SCHEMA,
    JsonCall,
    ResearchOutput,
    ResearchSubject,
    Usage,
)
from .web_search import (
    RESEARCH_QUERIES,
    WebResult,
    as_evidence,
    gather,
    research_queries,
)


def openai_client(
    p: ResolvedProvider, max_retries: int = DEFAULT_MAX_RETRIES
) -> OpenAI:
    api_key = os.environ.get(p.api_key_env) if p.api_key_env else "ollama"
    return (
        OpenAI(api_key=api_key, base_url=p.base_url, max_retries=max_retries)
        if p.base_url
        else OpenAI(api_key=api_key, max_retries=max_retries)
    )


class OpenAiCompatibleResearchProvider:
    def __init__(self, provider: ResolvedProvider) -> None:
        self.provider = provider
        self.name: str = provider.id
        self.model = provider.model
        self.client = openai_client(provider, max_retries=0)  # Patience retries
        self.patience = Patience()

    def _searching(self) -> bool:
        return bool(os.environ.get("TAVILY_API_KEY"))

    def worst_case(self, max_searches: int) -> Usage:
        return Usage(llm_calls=1, web_searches=max_searches if self._searching() else 0)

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
        """One structured answer. With max_searches > 0 and TAVILY_API_KEY set, the
        first max_searches queries are searched and the results put in the prompt."""
        self.patience.check()
        evidence: list[WebResult] = []
        ran = 0
        cuts: dict[str, int] | None = None
        if max_searches and search_queries is not None and self._searching():
            evidence, ran, cuts = gather(search_queries[:max_searches], slugs)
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
            content += f"\n\n{evidence_block(evidence)}"
        completion, waited = self.patience.call(
            lambda: self.client.chat.completions.create(
                model=self.model,
                messages=[
                    {"role": "system", "content": system},
                    {"role": "user", "content": content + suffix},
                ],
                response_format=response_format,
            )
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
        ).add(waited)
        served = getattr(completion, "model", None)
        return JsonCall(
            text or "",
            as_evidence(evidence),
            usage,
            served if isinstance(served, str) else None,
            cuts,
        )

    def research_worst_case(self) -> Usage:
        return self.worst_case(RESEARCH_QUERIES)

    def research(self, subject: ResearchSubject) -> ResearchOutput:
        today = datetime.now(UTC)
        call = self.call_json(
            RESEARCH_SYSTEM_PROMPT,
            research_user_prompt(subject, today),
            RESEARCH_JSON_SCHEMA,
            search_queries=research_queries(subject),
            slugs=subject.slugs,
            max_searches=RESEARCH_QUERIES,
        )
        return research_output(call, today)
