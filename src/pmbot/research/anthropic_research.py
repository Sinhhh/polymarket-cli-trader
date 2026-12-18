"""Research provider on Claude via the official Anthropic SDK.

- Anthropic's server-side web search tool does the searching (no extra key).
- Adaptive thinking; depth is controlled with output_config.effort.
- Structured output constrains the final answer to RESEARCH_JSON_SCHEMA.
- Server-side refusal fallbacks (`fallbacks="default"`) re-run a declined request
  on a fallback model inside the same call.
"""

from __future__ import annotations

from typing import Any

import anthropic

from ..utils.bot_config import str_setting
from .parse import parse_research_json
from .prompt import RESEARCH_SYSTEM_PROMPT, research_user_prompt
from .types import RESEARCH_JSON_SCHEMA, ResearchOutput, ResearchSubject

EFFORTS = ("low", "medium", "high", "xhigh", "max")
MAX_CONTINUATIONS = 4


def research_effort() -> str:
    e = str_setting("research.effort")
    return e if e in EFFORTS else "high"


class AnthropicResearchProvider:
    name = "anthropic"

    def __init__(self, model: str, client: anthropic.Anthropic | None = None) -> None:
        self.model = model
        self.client = client or anthropic.Anthropic()

    def research(self, subject: ResearchSubject) -> ResearchOutput:
        messages: list[dict[str, Any]] = [
            {"role": "user", "content": research_user_prompt(subject)}
        ]
        for _ in range(MAX_CONTINUATIONS + 1):
            with self.client.beta.messages.stream(
                model=self.model,
                max_tokens=32000,
                betas=["server-side-fallback-2026-07-01"],
                fallbacks="default",
                system=RESEARCH_SYSTEM_PROMPT,
                thinking={"type": "adaptive"},
                output_config={"effort": research_effort(), "format": {"type": "json_schema", "schema": RESEARCH_JSON_SCHEMA}},  # type: ignore[arg-type]
                tools=[
                    {"type": "web_search_20260318", "name": "web_search", "max_uses": 8}
                ],
                messages=messages,  # type: ignore[arg-type]
            ) as stream:
                response = stream.get_final_message()

            if response.stop_reason == "refusal":
                category = (
                    getattr(response.stop_details, "category", None) or "unspecified"
                )
                raise RuntimeError(
                    f"Research declined by the model (category: {category})."
                )
            # Server tool loop hit its iteration cap: append the turn unchanged and resume.
            if response.stop_reason == "pause_turn":
                messages.append({"role": "assistant", "content": response.content})
                continue
            if response.stop_reason == "max_tokens":
                raise RuntimeError(
                    "Research response was cut off (max_tokens). Try a lower research.effort."
                )
            text = "".join(b.text for b in response.content if b.type == "text")
            return parse_research_json(text)
        raise RuntimeError("Research did not finish after several continuations.")
