"""A research run that fails keeps its reason (0.10.1): charged its worst case
as before, now with research_usage.error and a RESEARCH_FAILED audit, so a
failure under cron is visible in `pmbot run --status` afterwards."""

from __future__ import annotations

import json
from typing import Any

import pytest

from conftest import make_market
from pmbot.commands import run as run_mod
from pmbot.commands import scan
from pmbot.db import create_db
from pmbot.research import ab
from pmbot.research.roles import failure_text, worst_case
from pmbot.utils.bot_config import set_bot_setting
from test_research_roles import RolesProv, research


class RateLimited(Exception):
    pass


class Failing(RolesProv):
    """The researcher fails with a rate-limit error (every call or only the n-th)."""

    def __init__(self, only: int | None = None, **kw: Any) -> None:
        super().__init__(**kw)
        self.only, self.n = only, 0

    def research(self, subject: Any) -> Any:
        self.n += 1
        if self.only is None or self.n == self.only:
            raise RateLimited(
                "429 rate_limit_error:\n  too many input tokens per minute"
            )
        return super().research(subject)


def failures(db: Any) -> list[dict[str, Any]]:
    return [
        dict(r)
        for r in db.execute(
            "SELECT market_id, research_mode, llm_calls, charged, error FROM research_usage WHERE error IS NOT NULL"
        )
    ]


def audits(db: Any) -> list[dict[str, Any]]:
    return [
        json.loads(p)
        for (p,) in db.execute(
            "SELECT payload FROM audit_log WHERE type = 'RESEARCH_FAILED' ORDER BY id"
        )
    ]


def test_failure_text_is_one_short_line() -> None:
    t = failure_text(RateLimited("a\n  b" + "x" * 500))
    assert t.startswith("RateLimited: a b") and "\n" not in t and len(t) == 300


def test_a_failed_analyze_keeps_its_reason() -> None:
    db, p = create_db(":memory:"), Failing()
    with pytest.raises(RateLimited):
        research(db, p)
    (f,) = failures(db)
    assert (
        f["charged"] == "worst_case"
        and f["llm_calls"] == worst_case(p, "single").llm_calls
    )
    assert (
        f["error"]
        == "RateLimited: 429 rate_limit_error: too many input tokens per minute"
    )
    (a,) = audits(db)
    assert (
        a["research_mode"] == "single" and a["shadow"] is False and "429" in a["error"]
    )


def test_a_failed_shadow_keeps_its_reason(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(ab, "_random", lambda: 0.0)
    set_bot_setting("research.ab_fraction", 0.5)
    db = create_db(":memory:")
    research(db, Failing(only=2))  # the roles shadow's researcher fails
    (f,) = failures(db)
    assert f["research_mode"] == "roles" and "429" in f["error"]
    assert audits(db)[0]["shadow"] is True


def test_a_failed_scan_market_keeps_its_reason(monkeypatch: pytest.MonkeyPatch) -> None:
    markets = [make_market(id=str(i), slug=f"m{i}") for i in range(3)]
    monkeypatch.setattr(scan, "list_top_markets", lambda **_: markets)
    monkeypatch.setattr(scan, "create_research_provider", lambda model=None: Failing())
    db = create_db(":memory:")
    r = scan.run_scan(db, limit=5, min_edge=0.0, min_liquidity=0)
    assert r.researched == 0 and len(r.skipped) == 3
    assert len(failures(db)) == 3 and len(audits(db)) == 3
    assert {f["market_id"] for f in failures(db)} == {"0", "1", "2"}


def test_the_runtime_shows_failed_research(monkeypatch: pytest.MonkeyPatch) -> None:
    markets = [make_market(id=str(i), slug=f"m{i}") for i in range(2)]
    monkeypatch.setattr(scan, "list_top_markets", lambda **_: markets)
    monkeypatch.setattr(scan, "create_research_provider", lambda model=None: Failing())
    monkeypatch.setattr(run_mod, "STEPS", [("scan", run_mod.step_scan)])
    db = create_db(":memory:")
    r = run_mod.run_cycle(db)
    assert r.status == "ok"  # the scan ran; the failures are research's, shown
    (st,) = r.steps
    assert st.counts["research_failed"] == 2 and st.warning is not None
    assert "2 research run(s) failed; first: RateLimited: 429" in st.warning
    assert "⚠ scan: 2 research run(s) failed" in run_mod.render_cycle(r)
    s = run_mod.runtime_status(db)
    assert len(s.failures_today) == 2
    text = run_mod.render_status(s)
    assert "2 research run(s) failed today" in text and "Last run, scan" in text
    assert "429 rate_limit_error" in text


def test_a_successful_run_records_no_error() -> None:
    db = create_db(":memory:")
    research(db, RolesProv())
    assert failures(db) == [] and audits(db) == []
    assert db.execute("SELECT error FROM research_usage").fetchone()[0] is None


def test_the_migration_is_idempotent(tmp_path: Any) -> None:
    path = str(tmp_path / "bot.db")
    create_db(path)
    db = create_db(path)
    cols = {r[1] for r in db.execute("PRAGMA table_info(research_usage)")}
    assert "error" in cols
