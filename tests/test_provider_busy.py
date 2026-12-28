"""A busy LLM provider (429, 503, 529; roadmap v0.11.7 part A): the request waits
and is sent again, the searches are not, and one busy provider stops the cycle's
research instead of failing market after market."""

from __future__ import annotations

import json
import threading
from email.utils import formatdate
from typing import Any

import anthropic
import httpx2
import pytest

import pmbot.research.anthropic_research as anthropic_mod
import pmbot.research.openai_research as openai_mod
from conftest import make_market
from pmbot.commands import run as run_mod
from pmbot.commands import scan
from pmbot.commands.review import build_review
from pmbot.db import create_db, now_sec
from pmbot.llm.providers import resolve_provider
from pmbot.research.account import account_problem
from pmbot.research.anthropic_research import AnthropicResearchProvider
from pmbot.research.busy import CYCLE_WAIT, Patience, ProviderBusy
from pmbot.research.openai_research import OpenAiCompatibleResearchProvider
from pmbot.research.roles import record_failure, run_research
from pmbot.utils.bot_config import set_bot_setting
from test_autonomy import (  # noqa: F401 — fixtures
    cycle,
    db,
    home,
    prov,
    runtime_positions,
)
from test_exits import held, off_scan, quoted, step
from test_history import output
from test_research_roles import RolesProv

# ruff: noqa: F811


class Clock:
    """Time that passes only while someone sleeps."""

    def __init__(self) -> None:
        self.now, self.slept = 1000.0, []  # type: tuple[float, list[float]]
        self.lock = threading.Lock()

    def __call__(self) -> float:
        return self.now

    def sleep(self, s: float) -> None:
        with self.lock:
            self.slept.append(round(s, 3))
            self.now += s


def patience(clock: Clock) -> Patience:
    return Patience(clock=clock, sleep=clock.sleep)


Reply = tuple[int, dict[str, Any], dict[str, str]]
BUSY: Reply = (429, {"error": {"code": 429, "message": "Provider returned error"}}, {})
ANSWER: Reply = (
    200,
    {
        "id": "x",
        "object": "chat.completion",
        "created": 1,
        "model": "m",
        "choices": [
            {
                "index": 0,
                "finish_reason": "stop",
                "message": {"role": "assistant", "content": '{"a": 1}'},
            }
        ],
        "usage": {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15},
    },
    {},
)


class Server:
    """Answers with the given replies, the last one for ever."""

    def __init__(self, *replies: Reply) -> None:
        self.replies, self.sent = list(replies), 0

    def __call__(self, request: httpx2.Request) -> httpx2.Response:
        self.sent += 1
        status, body, headers = (
            self.replies.pop(0) if len(self.replies) > 1 else self.replies[0]
        )
        return httpx2.Response(status, json=body, headers=headers)

    def client(self) -> httpx2.Client:
        return httpx2.Client(transport=httpx2.MockTransport(self))


@pytest.fixture
def searches(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    ran: list[str] = []

    def gather(
        queries: list[str], slugs: Any = ()
    ) -> tuple[list[Any], int, dict[str, int]]:
        ran.extend(queries)
        return [], len(queries), {}

    monkeypatch.setenv("TAVILY_API_KEY", "t")
    monkeypatch.setattr(openai_mod, "gather", gather)
    monkeypatch.setattr(anthropic_mod, "gather", gather)
    return ran


@pytest.fixture
def clock() -> Clock:
    return Clock()


def compatible(server: Server, clock: Clock) -> OpenAiCompatibleResearchProvider:
    p = OpenAiCompatibleResearchProvider(resolve_provider("gemini-2.5-flash"))
    p.client = p.client.with_options(http_client=server.client())
    p.patience = patience(clock)
    return p


@pytest.fixture(autouse=True)
def keys(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GOOGLE_API_KEY", "k")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "k")


def ask(p: Any) -> Any:
    return p.call_json("s", "u", {}, search_queries=["a", "b"], max_searches=2)


class TestWaiting:
    def test_only_the_llm_request_is_sent_again(
        self, searches: list[str], clock: Clock
    ) -> None:
        srv = Server(BUSY, BUSY, ANSWER)
        call = ask(compatible(srv, clock))
        assert call.text == '{"a": 1}' and srv.sent == 3
        assert searches == ["a", "b"] and clock.slept == [15, 30]
        assert (call.usage.llm_calls, call.usage.web_searches) == (1, 2)
        assert (call.usage.waits, call.usage.waited_seconds) == (2, 45)

    def test_it_gives_up_after_three_waits(
        self, searches: list[str], clock: Clock
    ) -> None:
        srv = Server(BUSY)
        p = compatible(srv, clock)
        with pytest.raises(ProviderBusy, match="Provider returned error") as e:
            ask(p)
        assert srv.sent == 4 and clock.slept == [15, 30, 60]
        assert e.value.started and (e.value.waits, e.value.waited) == (3, 105)
        assert account_problem(e.value) is None
        assert p.patience.gave_up
        # The next run asks nobody and searches nothing.
        with pytest.raises(ProviderBusy) as e:
            ask(p)
        assert not e.value.started and srv.sent == 4 and len(searches) == 2

    @pytest.mark.parametrize("status", [503, 529])
    def test_overloaded_is_busy_too(
        self, searches: list[str], clock: Clock, status: int
    ) -> None:
        srv = Server((status, {"error": {"message": "overloaded"}}, {}), ANSWER)
        ask(compatible(srv, clock))
        assert clock.slept == [15]

    @pytest.mark.parametrize(
        ("headers", "slept"),
        [
            ({"retry-after": "40"}, [40]),
            ({"retry-after-ms": "2500"}, [2.5]),
            ({"retry-after": "120"}, [120]),
            ({"retry-after": "0"}, [15]),
            ({"retry-after": "nan"}, [15]),
            ({"retry-after": "soon"}, [15]),
        ],
    )
    def test_retry_after_replaces_the_next_wait(
        self,
        searches: list[str],
        clock: Clock,
        headers: dict[str, str],
        slept: list[float],
    ) -> None:
        srv = Server((*BUSY[:2], headers), ANSWER)
        ask(compatible(srv, clock))
        assert clock.slept == slept

    def test_a_retry_after_date(
        self, searches: list[str], clock: Clock, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        import pmbot.research.busy as busy

        monkeypatch.setattr(busy.time, "time", lambda: 1_800_000_000.0)
        when = formatdate(1_800_000_050, usegmt=True)
        ask(compatible(Server((*BUSY[:2], {"retry-after": when}), ANSWER), clock))
        assert clock.slept == [50]

    def test_a_long_retry_after_ends_the_run_at_once(
        self, searches: list[str], clock: Clock
    ) -> None:
        srv = Server((*BUSY[:2], {"retry-after": "600"}), ANSWER)
        p = compatible(srv, clock)
        with pytest.raises(ProviderBusy):
            ask(p)
        assert srv.sent == 1 and clock.slept == [] and p.patience.gave_up

    def test_a_used_up_quota_is_an_account_error_without_a_wait(
        self, searches: list[str], clock: Clock
    ) -> None:
        msg = "Quota exceeded: GenerateRequestsPerDayPerProjectPerModel"
        srv = Server((429, {"error": {"code": 429, "message": msg}}, {}))
        p = compatible(srv, clock)
        with pytest.raises(Exception, match="PerDay") as e:
            ask(p)
        assert account_problem(e.value) == "LLM quota used up (429)"
        assert srv.sent == 1 and clock.slept == [] and not p.patience.gave_up

    def test_a_server_error_keeps_two_quick_retries(
        self, searches: list[str], clock: Clock
    ) -> None:
        srv = Server((500, {"error": {"message": "oops"}}, {}))
        p = compatible(srv, clock)
        with pytest.raises(Exception, match="oops"):
            ask(p)
        assert srv.sent == 3 and sum(clock.slept) < 3 and not p.patience.gave_up

    def test_a_refused_request_is_not_repeated(
        self, searches: list[str], clock: Clock
    ) -> None:
        srv = Server((400, {"error": {"message": "bad schema"}}, {}))
        with pytest.raises(Exception, match="bad schema"):
            ask(compatible(srv, clock))
        assert srv.sent == 1 and clock.slept == []

    def test_anthropic_waits_the_same_way(
        self, searches: list[str], clock: Clock
    ) -> None:
        set_bot_setting("research.search", "tavily")
        srv = Server((529, {"error": {"type": "overloaded_error"}}, {}))
        client = anthropic.Anthropic(max_retries=0, http_client=srv.client())
        p = AnthropicResearchProvider("claude-haiku-5-5", client=client)
        p.patience = patience(clock)
        with pytest.raises(ProviderBusy):
            ask(p)
        assert srv.sent == 4 and clock.slept == [15, 30, 60]
        assert searches == ["a", "b"]

    def test_the_sdks_do_not_retry_on_their_own(self) -> None:
        assert AnthropicResearchProvider("claude-haiku-5-5").client.max_retries == 0
        p = OpenAiCompatibleResearchProvider(resolve_provider("gemini-2.5-flash"))
        assert p.client.max_retries == 0

    def test_the_agent_keeps_the_sdks_retries(self) -> None:
        c = openai_mod.openai_client(resolve_provider("gemini-2.5-flash"))
        assert c.max_retries == 2


def busy_error() -> Exception:
    import openai

    req = httpx2.Request("POST", "https://llm.example/v1/chat/completions")
    return openai.RateLimitError(
        "Provider returned error", response=httpx2.Response(429, request=req), body=None
    )


class TestSharedWait:
    def test_nobody_sends_while_one_is_told_to_wait(self) -> None:
        """Real threads and time, with short waits."""
        import time

        p = Patience(waits=(0.4,))
        sent: list[float] = []
        t0 = time.monotonic()

        def first() -> str:
            sent.append(time.monotonic() - t0)
            if len(sent) == 1:
                raise busy_error()
            return "ok"

        def other() -> str:
            sent.append(time.monotonic() - t0)
            return "ok"

        a = threading.Thread(target=lambda: p.call(first))
        a.start()
        time.sleep(0.1)
        others = [threading.Thread(target=lambda: p.call(other)) for _ in range(2)]
        for t in others:
            t.start()
        for t in (a, *others):
            t.join(5)
        assert len(sent) == 4 and min(sent[1:]) >= 0.39

    def test_overlapping_waits_count_once(self, clock: Clock) -> None:
        p = patience(clock)
        assert p._extend(60) and p._extend(60)  # told at the same moment
        assert p.spent == 60

    def test_the_waits_of_a_cycle_have_a_limit(self, clock: Clock) -> None:
        p = patience(clock)
        n = 0

        def flaky() -> str:
            nonlocal n
            n += 1
            if n % 2:
                raise busy_error_after(100)
            return "ok"

        for _ in range(3):
            p.call(flaky)
        assert p.spent == 300 == CYCLE_WAIT and not p.gave_up
        with pytest.raises(ProviderBusy):
            p.call(flaky)
        assert p.gave_up and sum(clock.slept) == 300


def busy_error_after(seconds: int) -> Exception:
    e: Any = busy_error()
    e.response.headers["retry-after"] = str(seconds)
    return e


class Busy(RolesProv):
    """Research that waits as the real providers do, on a provider that is busy."""

    def __init__(self, clock: Clock, ok: int = 0) -> None:
        super().__init__()
        self.clock, self.ok, self.sent, self.runs = clock, ok, 0, 0
        self.patience = patience(clock)

    def research(self, subject: Any) -> Any:
        self.patience.check()
        self.runs += 1

        def send() -> Any:
            self.sent += 1
            if self.runs > self.ok:
                raise busy_error()
            return output()

        return self.patience.call(send)[0]


def scan_of(monkeypatch: Any, p: Any, n: int) -> None:
    ms = [make_market(id=str(i), slug=f"m{i}") for i in range(n)]
    monkeypatch.setattr(scan, "list_top_markets", lambda **_: ms)
    monkeypatch.setattr(scan, "create_research_provider", lambda model=None: p)


def used(conn: Any) -> list[tuple[Any, ...]]:
    return [
        tuple(r)
        for r in conn.execute("SELECT llm_calls, charged, error FROM research_usage")
    ]


class TestStoppingTheCycle:
    def test_a_scan_starts_no_more_markets(
        self, monkeypatch: pytest.MonkeyPatch, clock: Clock
    ) -> None:
        p = Busy(clock)
        scan_of(monkeypatch, p, 5)
        conn = create_db(":memory:")
        r = scan.run_scan(conn, limit=5, min_edge=0, min_liquidity=0, concurrency=1)
        assert p.runs == 1 and p.sent == 4
        ((calls, charged, error),) = used(conn)
        assert (calls, charged) == (1, "worst_case")
        assert error.startswith("ProviderBusy: ")
        assert r.not_started == 4 and r.research_blocked is None
        assert not r.budget_exhausted
        assert [s["reason"] for s in r.skipped].count("provider busy") == 4
        assert "provider is busy" in scan.render_scan(r)

    def test_a_scan_told_of_a_busy_provider_asks_it_nothing(
        self, monkeypatch: pytest.MonkeyPatch, clock: Clock
    ) -> None:
        p = Busy(clock)
        scan_of(monkeypatch, p, 3)
        known = patience(clock)
        with pytest.raises(ProviderBusy):
            known.call(lambda: (_ for _ in ()).throw(busy_error_after(600)))
        conn = create_db(":memory:")
        r = scan.run_scan(conn, limit=5, min_edge=0, min_liquidity=0, patience=known)
        assert p.runs == 0 and used(conn) == [] and r.not_started == 3
        assert not r.budget_exhausted

    def test_a_run_that_was_not_started_costs_nothing(self) -> None:
        conn = create_db(":memory:")
        p: Any = RolesProv()
        record_failure(conn, "1", "single", p, ProviderBusy("x", started=False))
        assert used(conn)[0][:2] == (0, "rejected")

    def test_a_role_run_shares_one_wait(
        self, searches: list[str], clock: Clock
    ) -> None:
        from pmbot.research import subject_from_market

        srv = Server(BUSY)
        p = compatible(srv, clock)
        with pytest.raises(ProviderBusy):
            run_research(p, subject_from_market(make_market()), "roles")
        assert srv.sent <= 8  # the researcher and one role, four requests each
        assert p.patience.spent <= CYCLE_WAIT
        assert len(searches) == 2  # the reviewer never started

    def test_held_refresh_tells_the_scan(
        self, db: Any, monkeypatch: pytest.MonkeyPatch, clock: Clock
    ) -> None:
        import pmbot.autonomy.steps as steps
        import pmbot.research as research

        held(db, monkeypatch)
        off_scan(monkeypatch, quoted(0.30))
        p = Busy(clock)
        monkeypatch.setattr(research, "create_research_provider", lambda model=None: p)
        scan_of(monkeypatch, p, 3)
        monkeypatch.setattr(steps, "Patience", lambda: patience(clock))
        r = cycle(db)
        assert p.runs == 1
        assert step(r, "held_refresh").counts["failed"] == 1
        assert step(r, "scan").counts["not_started"] == 3
        assert "provider busy" in (step(r, "scan").warning or "")
        p.ok = 99  # the next cycle asks again
        r = cycle(db)
        assert step(r, "held_refresh").counts["refreshed"] == 1

    def test_a_held_market_not_started_uses_no_place(
        self, db: Any, monkeypatch: pytest.MonkeyPatch, clock: Clock
    ) -> None:
        import pmbot.autonomy.steps as steps
        import pmbot.research as research
        from test_autonomy import markets, mk, on

        on(autonomy__max_entries_per_cycle=5)
        ms = [mk(i) for i in range(3)]
        markets(monkeypatch, *ms)
        cycle(db)
        assert len(runtime_positions(db)) == 3
        off_scan(
            monkeypatch,
            *[
                quoted(
                    0.3, id=m.id, slug=m.slug, category=m.category, event_id=m.event_id
                )
                for m in ms
            ],
        )
        p = Busy(clock)
        monkeypatch.setattr(research, "create_research_provider", lambda model=None: p)
        monkeypatch.setattr(steps, "Patience", lambda: patience(clock))
        r = cycle(db)
        places = db.execute(
            "SELECT COUNT(*) FROM audit_log WHERE type = 'HELD_REFRESH'"
        ).fetchone()[0]
        assert p.runs == places == 1
        assert step(r, "held_refresh").counts["not_started"] == 2

    def test_review_refresh_stops_too(
        self, db: Any, monkeypatch: pytest.MonkeyPatch, clock: Clock
    ) -> None:
        import pmbot.research as research
        from test_autonomy import markets, mk, on

        on(autonomy__max_entries_per_cycle=5)
        ms = [mk(i) for i in range(3)]
        markets(monkeypatch, *ms)
        cycle(db)
        db.execute("UPDATE research_reports SET expires_at = 1, created_at = 1")
        p = Busy(clock)
        monkeypatch.setattr(research, "create_research_provider", lambda model=None: p)
        data = build_review(db, paper=True, refresh=True)
        assert p.runs == 1
        assert any("provider busy" in n for n in data.notes)


class TestHeldAndTheDailyLimit:
    def test_the_scan_cannot_use_up_a_held_markets_research(
        self, db: Any, prov: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        held(db, monkeypatch)
        off_scan(monkeypatch, quoted(0.30))
        set_bot_setting("research.daily_limit", 1)  # used by the entry
        r = cycle(db)
        assert step(r, "held_refresh").counts["refreshed"] == 1

    def test_a_held_refresh_leaves_the_daily_limit_alone(
        self, db: Any, prov: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from pmbot.research import research_runs_today

        held(db, monkeypatch)
        before = research_runs_today(db)
        off_scan(monkeypatch, quoted(0.30))
        cycle(db)
        assert research_runs_today(db) == before

    def test_the_call_cap_still_stops_it(
        self, db: Any, prov: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        held(db, monkeypatch)
        off_scan(monkeypatch, quoted(0.30))
        set_bot_setting("research.max_llm_calls_per_day", 0)
        calls = prov.calls
        r = cycle(db)
        assert prov.calls == calls
        assert "max_llm_calls_per_day" in (step(r, "held_refresh").warning or "")

    def test_a_daily_limit_of_zero_means_no_research_at_all(
        self, db: Any, prov: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        held(db, monkeypatch)
        off_scan(monkeypatch, quoted(0.30))
        set_bot_setting("research.daily_limit", 0)
        calls = prov.calls
        r = cycle(db)
        assert prov.calls == calls
        assert "research.daily_limit is 0" in (step(r, "held_refresh").warning or "")


class TestStatus:
    def test_the_day_and_the_week(
        self, monkeypatch: pytest.MonkeyPatch, clock: Clock
    ) -> None:
        p = Busy(clock, ok=2)
        scan_of(monkeypatch, p, 6)
        monkeypatch.setattr(run_mod, "STEPS", [("scan", run_mod.step_scan)])
        import pmbot.autonomy.steps as steps

        monkeypatch.setattr(steps, "Patience", lambda: patience(clock))
        real = scan.run_scan
        monkeypatch.setattr(
            scan, "run_scan", lambda db, **k: real(db, **k, concurrency=1)
        )
        conn = create_db(":memory:")
        run_mod.run_cycle(conn)
        s = run_mod.runtime_status(conn)
        assert s.research["reports_today"] == 2 and s.research["failed_today"] == 1
        assert s.research["busy_today"] == 1 and s.research["not_started_today"] == 3
        assert (s.research["runs_7d"], s.research["busy_7d"]) == (3, 1)
        text = run_mod.render_status(s)
        assert "2 reports · 1 failed (1 provider busy) · 3 not started" in text
        assert "1 of 3 research runs in 7 days ended with a busy provider" in text
        assert "not fit for an evidence epoch" in text

    @pytest.mark.parametrize(("busy", "warns"), [(1, False), (2, True)])
    def test_it_warns_above_ten_percent(self, busy: int, warns: bool) -> None:
        conn = create_db(":memory:")
        conn.execute(
            "INSERT INTO runs (started_at, status) VALUES (?, 'ok')",
            (now_sec(),),
        )
        for i in range(10):
            conn.execute(
                "INSERT INTO research_usage (created_at, market_id, research_mode, llm_calls, web_searches, charged, error)"
                " VALUES (?, ?, 'single', 1, 0, 'measured', ?)",
                (now_sec(), str(i), "ProviderBusy: x" if i < busy else None),
            )
        text = run_mod.render_status(run_mod.runtime_status(conn))
        assert ("evidence epoch" in text) is warns

    def test_the_audit_says_how_long_a_run_waited(
        self, monkeypatch: pytest.MonkeyPatch, clock: Clock, searches: list[str]
    ) -> None:
        answer = json.dumps(output().model_dump(), default=str)
        body = json.loads(json.dumps(ANSWER[1]))
        body["choices"][0]["message"]["content"] = answer
        p = compatible(Server(BUSY, (200, body, {})), clock)
        scan_of(monkeypatch, p, 1)
        conn = create_db(":memory:")
        r = scan.run_scan(conn, limit=5, min_edge=0, min_liquidity=0)
        assert r.researched == 1
        assert _audit(conn, "RESEARCH_WAITED") == {
            "report_id": 1,
            "waits": 1,
            "waited_seconds": 15,
        }
        p = compatible(Server(BUSY), clock)
        scan_of(monkeypatch, p, 1)
        conn = create_db(":memory:")
        scan.run_scan(conn, limit=5, min_edge=0, min_liquidity=0)
        a = _audit(conn, "RESEARCH_FAILED")
        assert (a["waits"], a["waited_seconds"]) == (3, 105)


def _audit(conn: Any, kind: str) -> dict[str, Any]:
    (row,) = conn.execute("SELECT payload FROM audit_log WHERE type = ?", (kind,))
    d: dict[str, Any] = json.loads(row[0])
    return d
