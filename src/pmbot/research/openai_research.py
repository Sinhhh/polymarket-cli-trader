"""Research provider for OpenAI-compatible models (OpenAI, Gemini, xAI, Ollama).
These have no web search here: they answer from what they know, and the evidence
grade never passes C."""

from __future__ import annotations

import json
import os
from typing import Any

from openai import DEFAULT_MAX_RETRIES, OpenAI

from ..llm.providers import ResolvedProvider
from .busy import Patience
from .evidence import research_output
from .prompt import NO_SEARCH, RESEARCH_SYSTEM_PROMPT, research_user_prompt
from .types import (
    RESEARCH_JSON_SCHEMA,
    JsonCall,
    ResearchOutput,
    ResearchSubject,
    Usage,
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

    def worst_case(self, max_searches: int) -> Usage:
        return Usage(llm_calls=1)

    def call_json(
        self,
        system: str,
        user: str,
        schema: dict[str, Any],
        *,
        max_searches: int = 0,
    ) -> JsonCall:
        """One structured answer. With max_searches > 0 the model is told that there
        are no search results."""
        self.patience.check()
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
            content += f"\n\n{NO_SEARCH}"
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
            input_tokens=pt if isinstance(pt, int) else None,
            output_tokens=ct if isinstance(ct, int) else None,
        ).add(waited)
        served = getattr(completion, "model", None)
        return JsonCall(
            text or "",
            [],
            usage,
            served if isinstance(served, str) else None,
        )

    def research_worst_case(self) -> Usage:
        return self.worst_case(0)

    def research(self, subject: ResearchSubject) -> ResearchOutput:
        call = self.call_json(
            RESEARCH_SYSTEM_PROMPT,
            research_user_prompt(subject),
            RESEARCH_JSON_SCHEMA,
            max_searches=1,
        )
        return research_output(call)
