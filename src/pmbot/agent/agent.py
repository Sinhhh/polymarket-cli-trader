"""Conversational agent with a manual tool loop (a human approval step is needed before
any order, and the tools touch the local key and the local database).

Claude: official Anthropic SDK, adaptive thinking, server-side web search/fetch,
server-side refusal fallbacks. Other providers: OpenAI SDK function calling."""

from __future__ import annotations

import json
import os
import sqlite3
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, Literal, Protocol

import anthropic

from ..llm.providers import ResolvedProvider, assert_provider_configured, current_model
from ..research.openai_research import openai_client
from .tools import AGENT_SYSTEM_PROMPT, AGENT_TOOLS, AgentTool, ToolContext, run_tool

MAX_ITERATIONS = 12


@dataclass
class AgentEvent:
    type: Literal["tool_start", "tool_end", "server_tool", "notice"]
    name: str = ""
    input: Any = None
    is_error: bool = False
    message: str = ""


OnEvent = Callable[[AgentEvent], None] | None


class AgentSession(Protocol):
    model: str

    def send(self, user_text: str, on_event: OnEvent = None) -> str: ...


def create_agent(
    *,
    db: sqlite3.Connection,
    paper: bool,
    approve: Callable[[str], bool],
    model: str | None = None,
) -> AgentSession:
    ctx = ToolContext(db=db, paper=paper, approve=approve)
    p = assert_provider_configured(model or current_model())
    return ClaudeAgent(p.model, ctx) if p.id == "anthropic" else OpenAiAgent(p, ctx)


def _emit(on_event: OnEvent, e: AgentEvent) -> None:
    if on_event:
        on_event(e)


class ClaudeAgent:
    def __init__(self, model: str, ctx: ToolContext) -> None:
        self.model = model
        self.ctx = ctx
        self.client = anthropic.Anthropic()
        # Full assistant content (thinking, tool_use, server tool results) is appended
        # unchanged every turn: the history stays append-only so thinking blocks remain
        # valid on replay.
        self.messages: list[dict[str, Any]] = []
        self.tools: list[AgentTool] = [
            t for t in AGENT_TOOLS if not t.client_side_web_only
        ]

    def _tool_defs(self) -> list[dict[str, Any]]:
        defs: list[dict[str, Any]] = [
            {
                "name": t.name,
                "description": t.description,
                "input_schema": t.input_schema,
                "strict": True,
                "eager_input_streaming": True,
            }
            for t in self.tools
        ]
        defs += [
            {"type": "web_search_20260318", "name": "web_search", "max_uses": 5},
            {"type": "web_fetch_20260318", "name": "web_fetch", "max_uses": 5},
        ]
        return defs

    def send(self, user_text: str, on_event: OnEvent = None) -> str:
        self.messages.append({"role": "user", "content": user_text})
        schema_retried = False
        for _ in range(MAX_ITERATIONS):
            with self.client.beta.messages.stream(
                model=self.model,
                max_tokens=32000,
                betas=["server-side-fallback-2026-07-01"],
                fallbacks="default",
                system=AGENT_SYSTEM_PROMPT,
                thinking={"type": "adaptive"},
                output_config={"effort": "medium"},
                tools=self._tool_defs(),  # type: ignore[arg-type]
                messages=self.messages,  # type: ignore[arg-type]
            ) as stream:
                response = stream.get_final_message()

            # Output (a strict tool input) never matched its schema: discard the
            # response, run none of its tool calls, and send the request again.
            if response.stop_reason == "schema_enforcement_failed":
                if schema_retried:
                    return "The model's answer did not match the tool schema twice; please try again."
                schema_retried = True
                continue
            self.messages.append({"role": "assistant", "content": response.content})
            for b in response.content:
                if b.type == "server_tool_use":
                    _emit(on_event, AgentEvent("server_tool", name=b.name))

            # Check stop reasons before running any tool: a cut-off tool input must not execute.
            if response.stop_reason == "refusal":
                category = (
                    getattr(response.stop_details, "category", None) or "unspecified"
                )
                return f"The model declined this request ({category})."
            if response.stop_reason == "max_tokens":
                _emit(
                    on_event,
                    AgentEvent(
                        "notice", message="Response hit max_tokens and was cut off."
                    ),
                )
                return _text_of(response.content)
            if response.stop_reason == "pause_turn":
                continue  # server tool loop paused; resend to resume

            tool_uses = [b for b in response.content if b.type == "tool_use"]
            if response.stop_reason != "tool_use" or not tool_uses:
                return _text_of(response.content)

            # Execute every call from this turn and return all results in ONE user message.
            results = []
            for tu in tool_uses:
                _emit(on_event, AgentEvent("tool_start", name=tu.name, input=tu.input))
                content, is_error = run_tool(self.tools, tu.name, tu.input, self.ctx)
                _emit(on_event, AgentEvent("tool_end", name=tu.name, is_error=is_error))
                r: dict[str, Any] = {
                    "type": "tool_result",
                    "tool_use_id": tu.id,
                    "content": content,
                }
                if is_error:
                    r["is_error"] = True
                results.append(r)
            self.messages.append({"role": "user", "content": results})
        return "Stopped after too many tool steps. Ask a narrower question."


def _text_of(content: list[Any]) -> str:
    return "".join(b.text for b in content if b.type == "text").strip()


class OpenAiAgent:
    def __init__(self, provider: ResolvedProvider, ctx: ToolContext) -> None:
        self.model = provider.model
        self.ctx = ctx
        self.client = openai_client(provider)
        self.tools = [
            t
            for t in AGENT_TOOLS
            if not t.client_side_web_only
            or os.environ.get("TAVILY_API_KEY")
            or t.name == "web_fetch"
        ]
        self.messages: list[Any] = [{"role": "system", "content": AGENT_SYSTEM_PROMPT}]

    def send(self, user_text: str, on_event: OnEvent = None) -> str:
        self.messages.append({"role": "user", "content": user_text})
        tools: Any = [
            {
                "type": "function",
                "function": {
                    "name": t.name,
                    "description": t.description,
                    "parameters": t.input_schema,
                },
            }
            for t in self.tools
        ]
        for _ in range(MAX_ITERATIONS):
            res = self.client.chat.completions.create(
                model=self.model, messages=self.messages, tools=tools
            )
            if not res.choices:
                return ""
            msg = res.choices[0].message
            self.messages.append(msg.model_dump(exclude_none=True))
            calls = [tc for tc in (msg.tool_calls or []) if tc.type == "function"]
            if not calls:
                return (msg.content or "").strip()
            for call in calls:
                fn = call.function
                try:
                    tool_input = json.loads(fn.arguments or "{}")
                except json.JSONDecodeError:
                    self.messages.append(
                        {
                            "role": "tool",
                            "tool_call_id": call.id,
                            "content": "INVALID_JSON: arguments were not valid JSON",
                        }
                    )
                    continue
                _emit(
                    on_event, AgentEvent("tool_start", name=fn.name, input=tool_input)
                )
                content, is_error = run_tool(self.tools, fn.name, tool_input, self.ctx)
                _emit(on_event, AgentEvent("tool_end", name=fn.name, is_error=is_error))
                self.messages.append(
                    {"role": "tool", "tool_call_id": call.id, "content": content}
                )
        return "Stopped after too many tool steps. Ask a narrower question."
