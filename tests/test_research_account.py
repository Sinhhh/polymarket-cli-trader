"""Research reliability (0.10.2): account errors stop research for the scan and
are charged nothing; a free preflight catches most before any call; a response
that never matched the schema is sent again once."""

from __future__ import annotations

import json
from types import SimpleNamespace
from typing import Any

import anthropic
import httpx2
import openai
import pytest

from conftest import make_market
from pmbot.commands import run as run_mod
from pmbot.commands import scan
from pmbot.db import create_db
from pmbot.research.account import ResearchBlocked, account_problem
from pmbot.research.anthropic_research import AnthropicResearchProvider
from test_research_roles import RolesProv


def api_error(cls: type[anthropic.APIStatusError], status: int, msg: str) -> Any:
    req = httpx2.Request("POST", "https://api.anthropic.com/v1/messages")
    return cls(msg, response=httpx2.Response(status, request=req), body=None)


CREDIT = api_error(
    anthropic.BadRequestError,
    400,
    "Your credit balance is too low to access the Anthropic API.",
)


def test_account_errors_are_classified() -> None:
    assert "credit balance" in (account_problem(CREDIT) or "")
    assert "401" in (
        account_problem(api_error(anthropic.AuthenticationError, 401, "bad key")) or ""
    )
    assert "403" in (
        account_problem(api_error(anthropic.PermissionDeniedError, 403, "no")) or ""
    )
    assert "404" in (
        account_problem(api_error(anthropic.NotFoundError, 404, "m")) or ""
    )
    assert "credentials" in (
        account_problem(TypeError("Could not resolve authentication method.")) or ""
    )
    # Not account errors: the next run may well succeed.
    assert (
        account_problem(api_error(anthropic.BadRequestError, 400, "bad schema")) is None
    )
    assert account_problem(api_error(anthropic.RateLimitError, 429, "slow")) is None
    assert account_problem(TypeError("unrelated")) is None
    assert account_problem(RuntimeError("x")) is None
    assert account_problem(ResearchBlocked("why")) == "why"


def openai_error(status: int, msg: str, code: str | None = None) -> Any:
    req = httpx2.Request("POST", "https://openrouter.ai/api/v1/chat/completions")
    body = {"message": msg, "code": code}
    return openai.APIStatusError(
        msg, response=httpx2.Response(status, request=req), body=body
    )


@pytest.mark.parametrize(
    "status, msg, code",
    [
        (401, "User not found.", None),
        (402, "This request requires more credits, or fewer max_tokens.", None),
        (403, "Key limit exceeded", None),
        (404, "No endpoints found matching your data policy", None),
        (400, "API key not valid. Please pass a valid API key.", None),
        (429, "You exceeded your current quota", "insufficient_quota"),
        (429, "Rate limit exceeded: free-models-per-day", None),
        (429, "Quota exceeded: GenerateRequestsPerDayPerProjectPerModel", None),
    ],
)
def test_other_providers_account_errors_are_classified(
    status: int, msg: str, code: str | None
) -> None:
    assert str(status) in (account_problem(openai_error(status, msg, code)) or "")


@pytest.mark.parametrize(
    "status, msg",
    [
        (429, "Provider returned error"),
        (429, "Rate limit exceeded: free-models-per-min"),
        (400, "bad schema"),
        (403, "Your input was flagged by moderation"),
        (503, "overloaded"),
    ],
)
def test_other_providers_passing_errors_do_not_stop_research(
    status: int, msg: str
) -> None:
    assert account_problem(openai_error(status, msg)) is None


class Broke(RolesProv):
    """Every research call fails with a spent credit balance."""

    def __init__(self, **kw: Any) -> None:
        super().__init__(**kw)
        self.n = 0

    def research(self, subject: Any) -> Any:
        self.n += 1
        raise CREDIT


def usage_rows(db: Any) -> list[dict[str, Any]]:
    return [
        dict(r)
        for r in db.execute(
            "SELECT llm_calls, web_searches, charged, error FROM research_usage"
        )
    ]


def blocked_audits(db: Any) -> list[dict[str, Any]]:
    return [
        json.loads(p)
        for (p,) in db.execute(
            "SELECT payload FROM audit_log WHERE type = 'RESEARCH_BLOCKED'"
        )
    ]


def test_a_scan_stops_research_at_the_first_account_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    markets = [make_market(id=str(i), slug=f"m{i}") for i in range(5)]
    p = Broke()
    monkeypatch.setattr(scan, "list_top_markets", lambda **_: markets)
    monkeypatch.setattr(scan, "create_research_provider", lambda model=None: p)
    db = create_db(":memory:")
    r = scan.run_scan(db, limit=5, min_edge=0.0, min_liquidity=0, concurrency=1)
    assert r.research_blocked and "credit balance" in r.research_blocked
    assert r.researched == 0 and len(r.skipped) == 5
    assert p.n <= 2  # the one that failed, and at most one already started
    rows = usage_rows(db)
    assert rows and all(x["charged"] == "rejected" for x in rows)
    assert sum(x["llm_calls"] + x["web_searches"] for x in rows) == 0
    assert len(blocked_audits(db)) == 1
    assert not r.budget_exhausted
    assert "Research blocked: Anthropic credit balance too low" in scan.render_scan(r)


class Preflighted(RolesProv):
    def __init__(self, err: BaseException, **kw: Any) -> None:
        super().__init__(**kw)
        self.err, self.n = err, 0

    def preflight(self) -> None:
        raise self.err

    def research(self, subject: Any) -> Any:
        self.n += 1
        return super().research(subject)


def test_a_failed_preflight_starts_no_research(monkeypatch: pytest.MonkeyPatch) -> None:
    markets = [make_market(id=str(i), slug=f"m{i}") for i in range(3)]
    p = Preflighted(api_error(anthropic.AuthenticationError, 401, "invalid x-api-key"))
    monkeypatch.setattr(scan, "list_top_markets", lambda **_: markets)
    monkeypatch.setattr(scan, "create_research_provider", lambda model=None: p)
    db = create_db(":memory:")
    r = scan.run_scan(db, limit=5, min_edge=0.0, min_liquidity=0)
    assert p.n == 0 and r.researched == 0 and "401" in (r.research_blocked or "")
    assert all("research blocked" in s["reason"] for s in r.skipped)
    assert usage_rows(db) == [] and len(blocked_audits(db)) == 1


def test_a_preflight_error_that_is_not_the_account_is_ignored(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    markets = [make_market(id="0", slug="m0")]
    p = Preflighted(ConnectionError("blip"))
    monkeypatch.setattr(scan, "list_top_markets", lambda **_: markets)
    monkeypatch.setattr(scan, "create_research_provider", lambda model=None: p)
    r = scan.run_scan(create_db(":memory:"), limit=5, min_edge=0.0, min_liquidity=0)
    assert p.n == 1 and r.researched == 1 and r.research_blocked is None


def test_the_runtime_shows_blocked_research_until_it_works_again(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    markets = [make_market(id=str(i), slug=f"m{i}") for i in range(3)]
    monkeypatch.setattr(scan, "list_top_markets", lambda **_: markets)
    monkeypatch.setattr(scan, "create_research_provider", lambda model=None: Broke())
    monkeypatch.setattr(run_mod, "STEPS", [("scan", run_mod.step_scan)])
    db = create_db(":memory:")
    (st,) = run_mod.run_cycle(db).steps
    assert st.counts["research_blocked"] == 1
    assert st.warning and st.warning.startswith("research blocked: Anthropic credit")
    s = run_mod.runtime_status(db)
    assert s.research_blocked and "credit balance" in s.research_blocked["reason"]
    assert "⛔ Research blocked: Anthropic credit balance too low" in (
        run_mod.render_status(s)
    )
    # Topped up: the next scan researches, and the block is gone.
    monkeypatch.setattr(
        scan, "create_research_provider", lambda model=None: RolesProv()
    )
    db.execute("DELETE FROM research_reports")
    run_mod.run_cycle(db)
    assert run_mod.runtime_status(db).research_blocked is None


# --- schema_enforcement_failed ------------------------------------------------


class Stream:
    def __init__(self, msg: Any) -> None:
        self.msg = msg

    def __enter__(self) -> Stream:
        return self

    def __exit__(self, *a: Any) -> None:
        return None

    def get_final_message(self) -> Any:
        return self.msg


def message(stop: str, text: str = "") -> Any:
    return SimpleNamespace(
        stop_reason=stop,
        stop_details=None,
        content=[SimpleNamespace(type="text", text=text)] if text else [],
        usage=SimpleNamespace(input_tokens=10, output_tokens=5, server_tool_use=None),
    )


class Client:
    def __init__(self, replies: list[Any]) -> None:
        self.replies, self.sent = list(replies), 0
        self.beta = SimpleNamespace(messages=SimpleNamespace(stream=self._stream))
        self.models = SimpleNamespace(retrieve=lambda model: None)

    def _stream(self, **kw: Any) -> Stream:
        self.sent += 1
        return Stream(self.replies.pop(0))


def test_a_schema_failure_is_sent_again_once() -> None:
    c = Client([message("schema_enforcement_failed"), message("end_turn", '{"a": 1}')])
    p = AnthropicResearchProvider("claude-sonnet-5-6", client=c)  # type: ignore[arg-type]
    call = p.call_json("s", "u", {"type": "object"})
    assert call.text == '{"a": 1}' and c.sent == 2 and call.usage.llm_calls == 2


def test_two_schema_failures_fail_the_run() -> None:
    c = Client([message("schema_enforcement_failed")] * 2)
    p = AnthropicResearchProvider("claude-sonnet-5-6", client=c)  # type: ignore[arg-type]
    with pytest.raises(RuntimeError, match="schema_enforcement_failed"):
        p.call_json("s", "u", {"type": "object"})
    assert c.sent == 2
