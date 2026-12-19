"""Pre-event eligibility gate: no research once the result may be public."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from conftest import make_market
from pmbot.cli.json_out import error_code
from pmbot.db import create_db
from pmbot.db.repo import apply_buy_fill
from pmbot.history import store
from pmbot.polymarket.normalize import normalize_market
from pmbot.polymarket.types import PmOutcome
from pmbot.research import get_research, store_research
from pmbot.research.eligibility import ResearchBlockedError, market_timing
from test_history import Prov, analyze, output

NOW = datetime(2026, 12, 19, 14, 4, tzinfo=UTC)


def iso(delta_hours: float) -> str:
    return (datetime.now(UTC) + timedelta(hours=delta_hours)).isoformat()


def at(delta_hours: float) -> str:
    return (NOW + timedelta(hours=delta_hours)).isoformat()


def in_play(**over: Any) -> Any:
    # The CS2 case from the smoke run: started at 12:00Z, analyzed at 14:04Z, end 18:00Z.
    return make_market(event_start=iso(-2), end_date=iso(4), category="Sports", **over)


@pytest.fixture
def home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("PM_BOT_HOME", str(tmp_path))
    return tmp_path


@pytest.fixture
def prov(monkeypatch: pytest.MonkeyPatch) -> Prov:
    import pmbot.research as research

    p = Prov()
    monkeypatch.setattr(research, "create_research_provider", lambda model=None: p)
    return p


class TestTiming:
    now = NOW.timestamp()

    @pytest.mark.parametrize(
        ("over", "status"),
        [
            (
                {
                    "closed": True,
                    "yes": PmOutcome("Yes", "y", 1.0),
                    "no": PmOutcome("No", "n", 0.0),
                },
                "RESOLVED",
            ),
            ({"closed": True}, "CLOSED"),
            ({"uma_resolution_status": "proposed"}, "RESULT_PENDING"),
            ({"uma_resolution_status": "disputed"}, "RESULT_PENDING"),
            ({"uma_resolution_status": "requested"}, "RESULT_PENDING"),
            ({"end_date": at(-0.5)}, "POST_END"),
            ({"event_start": at(-2.07), "end_date": at(3.9)}, "IN_PLAY"),
            (
                {"event_start": at(0)},
                "IN_PLAY",
            ),  # starting this second counts as started
            ({"event_start": at(3), "end_date": at(9)}, "PRE_EVENT"),
            ({"end_date": at(24 * 30)}, "OPEN_WINDOW"),
            ({"end_date": None}, "TIMING_UNKNOWN"),
        ],
    )
    def test_status(self, over: dict[str, Any], status: str) -> None:
        t = market_timing(make_market(**over), self.now)
        assert t.status == status
        assert t.research_allowed is (
            status in ("PRE_EVENT", "OPEN_WINDOW", "TIMING_UNKNOWN")
        )

    def test_v2_active_is_an_open_market_not_a_pending_result(self) -> None:
        # Live markets report resolution_status "active" while trading normally.
        assert (
            market_timing(make_market(resolution_status="active"), self.now).status
            == "OPEN_WINDOW"
        )

    def test_normalize_reads_game_start_not_market_creation(self) -> None:
        raw = SimpleNamespace(
            id="7913227",
            slug="cs2",
            question="Q?",
            state=SimpleNamespace(
                start_date=datetime(2026, 12, 18, 23, 5, tzinfo=UTC),  # market created
                end_date=datetime(2026, 12, 19, 18, 0, tzinfo=UTC),
                active=True,
                closed=False,
                accepting_orders=True,
            ),
            sports=SimpleNamespace(
                game_start_time=datetime(2026, 12, 19, 12, 0, tzinfo=UTC)
            ),
        )
        m = normalize_market(raw)
        assert m.event_start is not None and m.event_start.startswith(
            "2026-12-19T12:00"
        )
        assert market_timing(m, self.now).status == "IN_PLAY"

    def test_markets_without_sports_data_have_no_event_start(self) -> None:
        raw = SimpleNamespace(
            id="1", slug="x", question="Q?", state=SimpleNamespace(end_date=None)
        )
        assert normalize_market(raw).event_start is None


class TestGetResearch:
    def test_blocks_before_the_provider_is_called(self, home: Path, prov: Prov) -> None:
        db = create_db(":memory:")
        with pytest.raises(ResearchBlockedError, match="IN_PLAY"):
            get_research(db, in_play(), market_prob=0.5)
        assert prov.calls == 0
        assert db.execute("SELECT COUNT(*) FROM research_reports").fetchone()[0] == 0

    def test_refresh_does_not_bypass_the_gate(self, home: Path, prov: Prov) -> None:
        db = create_db(":memory:")
        with pytest.raises(ResearchBlockedError):
            get_research(db, in_play(), refresh=True, market_prob=0.5)
        assert prov.calls == 0

    def test_disputed_result_is_blocked(self, home: Path, prov: Prov) -> None:
        db = create_db(":memory:")
        with pytest.raises(ResearchBlockedError, match="disputed"):
            get_research(
                db, make_market(uma_resolution_status="disputed"), market_prob=0.99
            )
        assert prov.calls == 0

    def test_pre_event_research_runs_and_records_timing(
        self, home: Path, prov: Prov
    ) -> None:
        db = create_db(":memory:")
        m = make_market(event_start=iso(3), end_date=iso(6))
        assert get_research(db, m, market_prob=0.5) is not None and prov.calls == 1
        timing = store.events(db, store.FORECAST)[0]["payload"]["timing"]
        assert (
            timing["status"] == "PRE_EVENT" and timing["event_start"] == m.event_start
        )

    def test_cached_report_is_still_readable(self, home: Path, prov: Prov) -> None:
        db = create_db(":memory:")
        store_research(db, in_play(), prov, output(), 0.5)  # type: ignore[arg-type]
        got = get_research(db, in_play(), cache_only=True, market_prob=0.5)
        assert got is not None and prov.calls == 0

    def test_error_code(self) -> None:
        err = ResearchBlockedError(in_play(), market_timing(in_play()))
        assert error_code(err) == "RESEARCH_BLOCKED"


class TestAnalyze:
    def test_in_play_market_is_refused_even_with_a_cached_report(
        self, home: Path, prov: Prov
    ) -> None:
        db = create_db(":memory:")
        store_research(db, in_play(), prov, output(), 0.5)  # type: ignore[arg-type]
        with pytest.raises(ResearchBlockedError):
            analyze(db, market=in_play())
        assert prov.calls == 0
        assert store.events(db, store.DECISION) == []
        assert db.execute("SELECT COUNT(*) FROM edge_history").fetchone()[0] == 0

    def test_decision_records_timing(self, home: Path, prov: Prov) -> None:
        db = create_db(":memory:")
        d = analyze(db, market=make_market(event_start=iso(3), end_date=iso(6)))
        assert d.timing["status"] == "PRE_EVENT"
        payload = store.events(db, store.DECISION)[0]["payload"]
        assert payload["timing"]["status"] == "PRE_EVENT"
        assert payload["market"]["event_start"] is not None

    def test_unknown_timing_is_allowed_with_a_warning(
        self, home: Path, prov: Prov
    ) -> None:
        db = create_db(":memory:")
        d = analyze(db, market=make_market(end_date=None))
        assert d.timing["status"] == "TIMING_UNKNOWN"
        assert any("Timing unknown" in w for w in d.warnings)

    def test_agent_tool_returns_the_block_as_an_error(
        self, home: Path, prov: Prov, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from pmbot.agent import tools

        monkeypatch.setattr(tools, "resolve_market", lambda ref: in_play())
        db = create_db(":memory:")
        ctx = tools.ToolContext(db=db, paper=True, approve=lambda _: False)
        content, is_error = tools.run_tool(
            tools.AGENT_TOOLS,
            "analyze_market",
            {"market": "cs2", "refresh": False},
            ctx,
        )
        assert is_error and "Research blocked" in content and prov.calls == 0


def test_scan_skips_markets_whose_result_may_be_public(
    home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from pmbot.commands import scan

    markets = [
        make_market(id="1", slug="open"),
        in_play(id="2", slug="live-match"),
        make_market(id="3", slug="past-end", end_date=iso(-1)),
    ]
    p = Prov()
    monkeypatch.setattr(scan, "list_top_markets", lambda **_: markets)
    monkeypatch.setattr(scan, "create_research_provider", lambda model=None: p)
    db = create_db(":memory:")
    res = scan.run_scan(db, limit=5, min_edge=0.0, min_liquidity=0)
    assert p.calls == 1 and res.scanned == 1
    skipped = {s["market"]: s["reason"] for s in res.skipped}
    assert skipped["live-match"].startswith("IN_PLAY") and skipped[
        "past-end"
    ].startswith("POST_END")
    edged = {r[0] for r in db.execute("SELECT market_id FROM edge_history").fetchall()}
    assert edged == {"1"}


def test_review_keeps_showing_in_play_positions_but_never_refreshes(
    home: Path, prov: Prov, monkeypatch: pytest.MonkeyPatch
) -> None:
    from pmbot.commands import review
    from pmbot.polymarket.public import MarketFetch
    from test_review import book, fill

    m = in_play(best_bid=0.59, best_ask=0.61, last_trade_price=0.6)
    monkeypatch.setattr(
        review,
        "fetch_markets_by_ids",
        lambda ids, *, closed: MarketFetch({m.id: m}, []),
    )
    monkeypatch.setattr(review, "fetch_order_book", lambda a: book([(0.6, 1000)], a))
    db = create_db(":memory:")
    store_research(db, m, prov, output(), 0.4)  # type: ignore[arg-type]  stale: market moved 20pp
    apply_buy_fill(db, fill(shares=10, price=0.4))
    data = review.build_review(db, paper=True, refresh=True)
    row = data.rows[0]
    assert prov.calls == 0
    assert row.timing == "IN_PLAY" and row.action == "REFRESH"
    assert "research blocked" in row.reason
    assert any("Refresh skipped 1 market" in n for n in data.notes)


def test_forecast_evaluation_does_not_score_in_play_forecasts(home: Path) -> None:
    from pmbot.eval.forecast import load_forecasts

    db = create_db(":memory:")
    m = make_market(event_start=iso(-1), end_date=iso(3))
    # Written directly, as a forecast made before the gate existed would have been.
    store_research(db, m, Prov(), output(), 0.5)  # type: ignore[arg-type]
    rec = load_forecasts(db)[0]
    assert rec.timing == "IN_PLAY" and rec.status == "in_play"
