"""Data is read again after research and before money (roadmap v0.11.1 §3)."""

from __future__ import annotations

import time
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from conftest import make_market, serve_fresh
from pmbot.commands import scan
from pmbot.db import create_db
from pmbot.eval.forecast import evaluate_forecasts
from pmbot.history import store
from pmbot.polymarket import fresh
from pmbot.polymarket.public import MarketFetch
from pmbot.polymarket.types import PmOutcome
from pmbot.trading.orders import (
    CommitRefusedError,
    OrderRejectedError,
    commit_prepared,
    execute_order,
    prepare_order,
)
from pmbot.utils.bot_config import set_bot_setting
from test_history import Prov, all_events, analyze, output
from test_paper_depth import req

BIDS, ASKS = [("0.48", "1000")], [("0.52", "100000")]


def quoted(p: float, **over: Any) -> Any:
    return make_market(
        yes=PmOutcome("Yes", "yes-asset", p),
        no=PmOutcome("No", "no-asset", round(1 - p, 4)),
        best_bid=round(p - 0.01, 4),
        best_ask=round(p + 0.01, 4),
        last_trade_price=p,
        **over,
    )


class Moving(Prov):
    """The market moves while the model works."""

    def __init__(self, after: Any) -> None:
        super().__init__(output(probability_yes=0.6))
        self.after = after

    def research(self, subject: Any) -> Any:
        if isinstance(self.after, Exception):
            fresh.fetcher = lambda ids: MarketFetch({}, ids, "ConnectionError: down")
        else:
            serve_fresh(self.after)
        return super().research(subject)


def setup(monkeypatch: Any, after: Any) -> Any:
    import pmbot.research as research

    p = Moving(after)
    monkeypatch.setattr(research, "create_research_provider", lambda model=None: p)
    monkeypatch.setattr(scan, "create_research_provider", lambda model=None: p)
    return p


def run_scan(db: Any, monkeypatch: Any, before: Any) -> Any:
    monkeypatch.setattr(scan, "list_top_markets", lambda **_: [before])
    return scan.run_scan(db, limit=5, min_edge=0.0, min_liquidity=0)


class TestDecision:
    def test_scan_prices_the_edge_on_the_new_quote(self, monkeypatch: Any) -> None:
        after = quoted(0.53)
        setup(monkeypatch, after)
        db = create_db(":memory:")
        r = run_scan(db, monkeypatch, quoted(0.50))
        (row,) = r.rows
        assert row.market_prob == pytest.approx(0.53) and row.stale is None
        assert r.markets["501"] is after
        (sig,) = all_events(db, store.SCAN_SIGNAL)
        assert sig["payload"]["quote"]["best_bid"] == 0.52
        assert db.execute("SELECT edge FROM alerts").fetchone()[0] == pytest.approx(
            0.07
        )

    def test_an_ask_that_collapsed_during_research_gives_no_alert(
        self, monkeypatch: Any
    ) -> None:
        setup(monkeypatch, quoted(0.20))
        db = create_db(":memory:")
        r = run_scan(db, monkeypatch, quoted(0.50))
        assert [x.stale is not None for x in r.rows] == [True]
        assert db.execute("SELECT COUNT(*) FROM alerts").fetchone()[0] == 0
        assert all_events(db, store.SCAN_SIGNAL) == []

    @pytest.mark.parametrize("after", ["failed", "in_play"])
    def test_no_quote_or_a_started_event_gives_no_edge(
        self, monkeypatch: Any, after: str
    ) -> None:
        started = (datetime.now(UTC) - timedelta(minutes=1)).isoformat()
        setup(
            monkeypatch,
            (
                ConnectionError("down")
                if after == "failed"
                else quoted(0.5, event_start=started)
            ),
        )
        db = create_db(":memory:")
        r = run_scan(db, monkeypatch, quoted(0.50))
        assert r.rows == [] and r.researched == 1
        assert ("down" if after == "failed" else "IN_PLAY") in r.skipped[0]["reason"]
        for t in ("alerts", "edge_history"):
            assert db.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0] == 0

    def test_analyze_sizes_on_the_new_quote(self, monkeypatch: Any) -> None:
        setup(monkeypatch, quoted(0.52))
        d = analyze(create_db(":memory:"), market=quoted(0.50))
        assert d.edge.market_prob == pytest.approx(0.52)
        assert d.market.best_ask == 0.53 and d.kelly.best_ask == 0.53

    def test_analyze_gives_no_size_when_the_quote_cannot_be_read(
        self, monkeypatch: Any
    ) -> None:
        setup(monkeypatch, ConnectionError("down"))
        d = analyze(create_db(":memory:"), market=quoted(0.50))
        assert d.edge is None and d.kelly is None and d.risk_gate is None
        assert any("down" in w for w in d.warnings)

    def test_analyze_says_that_the_market_moved(self, monkeypatch: Any) -> None:
        setup(monkeypatch, quoted(0.40))
        d = analyze(create_db(":memory:"), market=quoted(0.50))
        assert any("while the research ran" in w for w in d.warnings)

    def test_a_cached_report_costs_no_second_read(self, monkeypatch: Any) -> None:
        setup(monkeypatch, quoted(0.50))
        db = create_db(":memory:")
        analyze(db, market=quoted(0.50))
        monkeypatch.setattr(fresh, "fetcher", lambda ids: pytest.fail("network"))
        assert analyze(db, market=quoted(0.50)).edge is not None


class TestExecution:
    @pytest.fixture
    def db(self, monkeypatch: Any, stub_book: Any) -> Any:
        setup(monkeypatch, quoted(0.50))
        stub_book(BIDS, ASKS)
        db = create_db(":memory:")
        analyze(db, market=quoted(0.50))
        return db

    @staticmethod
    def order(source: str, market: Any) -> Any:
        if source == "runtime":
            set_bot_setting("autonomy.paper", True)
        return req(source=source, approved=True, shares=10, market=market)

    @pytest.mark.parametrize("source", ["runtime", "agent", "analyze"])
    @pytest.mark.parametrize(
        ("now", "why"),
        [
            ({"event_start": "2020-01-01T00:00:00Z"}, "IN_PLAY"),
            ({"end_date": "2020-01-01T00:00:00Z"}, "POST_END"),
            ({"uma_resolution_status": "proposed"}, "RESULT_PENDING"),
        ],
    )
    def test_an_ai_buy_needs_an_event_still_ahead(
        self, db: Any, source: str, now: Any, why: str
    ) -> None:
        old = quoted(0.50)
        serve_fresh(replace(old, **now))
        with pytest.raises(OrderRejectedError, match=why):
            prepare_order(db, self.order(source, old))

    def test_a_moved_gamma_price_refuses(self, db: Any) -> None:
        old = quoted(0.50)
        quoted(0.58)
        with pytest.raises(OrderRejectedError, match="no longer valid.*moved"):
            prepare_order(db, self.order("agent", old))

    def test_a_moved_book_refuses_when_gamma_lags(
        self, db: Any, stub_book: Any
    ) -> None:
        stub_book([("0.39", "1000")], [("0.41", "100000")])
        with pytest.raises(OrderRejectedError, match="CLOB.*moved"):
            prepare_order(db, self.order("runtime", quoted(0.50)))

    def test_a_failed_read_refuses_before_any_ledger_row(
        self, db: Any, monkeypatch: Any
    ) -> None:
        monkeypatch.setattr(
            fresh, "fetcher", lambda ids: MarketFetch({}, ids, "TimeoutError: slow")
        )
        with pytest.raises(OrderRejectedError, match="slow"):
            prepare_order(db, self.order("agent", quoted(0.50)))
        assert db.execute("SELECT COUNT(*) FROM orders").fetchone()[0] == 0

    def test_a_reader_that_raises_refuses_too(self, db: Any, monkeypatch: Any) -> None:
        def broken(ids: Any) -> Any:
            raise ConnectionError("no route")

        monkeypatch.setattr(fresh, "fetcher", broken)
        with pytest.raises(OrderRejectedError, match="no route"):
            prepare_order(db, self.order("agent", quoted(0.50)))

    def test_the_order_records_the_fresh_market(self, db: Any) -> None:
        old = quoted(0.50)
        new = quoted(0.51)
        p = prepare_order(db, self.order("agent", old))
        assert p.req.market is new and p.req.market_prob == pytest.approx(0.51)

    def test_the_commit_reads_the_clock_again(self, db: Any, monkeypatch: Any) -> None:
        start = time.time() + 60
        m = quoted(0.50, event_start=datetime.fromtimestamp(start, UTC).isoformat())
        p = prepare_order(db, self.order("runtime", m))
        import pmbot.trading.orders as orders

        real = orders.market_timing
        monkeypatch.setattr(orders, "market_timing", lambda x: real(x, start + 1))
        with pytest.raises(CommitRefusedError, match="IN_PLAY"):
            commit_prepared(db, p)
        assert db.execute("SELECT COUNT(*) FROM orders").fetchone()[0] == 0

    def test_a_manual_order_is_the_users_decision(
        self, db: Any, monkeypatch: Any
    ) -> None:
        monkeypatch.setattr(fresh, "fetcher", lambda ids: pytest.fail("network"))
        assert execute_order(db, req(shares=10, market=quoted(0.50))).ok


class TestBaseline:
    def test_both_quotes_are_stored(self, monkeypatch: Any) -> None:
        setup(monkeypatch, quoted(0.53))
        db = create_db(":memory:")
        run_scan(db, monkeypatch, quoted(0.50))
        r = db.execute("SELECT * FROM research_reports").fetchone()
        assert r["market_prob_at"] == 0.5 and r["market_prob_after"] == 0.53
        assert r["quote_at"] <= r["quote_after_at"]

    def test_a_failed_second_read_leaves_the_first(self, monkeypatch: Any) -> None:
        setup(monkeypatch, ConnectionError("down"))
        db = create_db(":memory:")
        analyze(db, market=quoted(0.50))
        r = db.execute("SELECT * FROM research_reports").fetchone()
        assert r["quote_at"] and r["market_prob_after"] is None

    def test_skill_is_measured_on_the_later_quote(self, monkeypatch: Any) -> None:
        setup(monkeypatch, quoted(0.53))
        db = create_db(":memory:")
        now = int(time.time())
        for i, after in ((1, 0.9), (2, None)):
            analyze(db, market=quoted(0.50, id=str(i), slug=f"m{i}"))
            db.execute(
                "UPDATE research_reports SET market_prob_after = ?, created_at = ? WHERE market_id = ?",
                (after, now - 100, str(i)),
            )
            db.execute(
                "UPDATE edge_history SET resolved_outcome = 1, resolved_at = ? WHERE market_id = ?",
                (now, str(i)),
            )
        ev = evaluate_forecasts(db, days=30)
        first = next(m for m in ev.metrics if m.cohort == "first")
        assert first.brier_market == pytest.approx((0.01 + 0.25) / 2)
        assert ev.overview.baseline_after_research == 1
        assert ev.overview.baseline_before_research == 1
