"""Held positions are researched again, judged net of fees, and never sold for
lack of a report (roadmap v0.11.1 §5)."""

from __future__ import annotations

import json
import time
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

import pmbot.trading.orders as orders
from conftest import make_market
from pmbot.autonomy import steps as auto
from pmbot.cli.parse_args import parse_args
from pmbot.commands import run as run_mod
from pmbot.commands import scan
from pmbot.commands.review import build_review, handle_review, review_position
from pmbot.db import now_sec
from pmbot.eval.exits import RULES, load_positions, replay
from pmbot.polymarket.types import FeeParams
from pmbot.risk.mandate import engage_kill_switch
from pmbot.trading.liquidation import estimate_liquidation
from pmbot.utils.bot_config import set_bot_setting
from test_autonomy import (  # noqa: F401 — fixtures
    _runtime_position,
    cycle,
    db,
    decisions,
    home,
    markets,
    mk,
    on,
    prov,
    runtime_positions,
)
from test_fresh_data import quoted
from test_history import output
from test_review import NOW, book, far_end, pos, report

# ruff: noqa: F811

DAY = 86_400


def step(r: Any, name: str) -> Any:
    return next(s for s in r.steps if s.name == name)


def thinks(prov: Any, p: float) -> None:
    prov.out = output(
        probability_yes=p,
        probability_low=round(max(p - 0.05, 0.01), 2),
        probability_high=round(min(p + 0.05, 0.99), 2),
    )


def held(db: Any, monkeypatch: Any, **over: Any) -> tuple[Any, dict[str, Any]]:
    """An open runtime position, whose market has left the scan."""
    m = quoted(0.50, **over)
    p = _runtime_position(db, monkeypatch, m)
    return m, p


def off_scan(monkeypatch: Any, *ms: Any) -> None:
    markets(monkeypatch, *ms)
    monkeypatch.setattr(scan, "list_top_markets", lambda **_: [])


def age_reports(db: Any, seconds: float) -> None:
    db.execute(
        "UPDATE research_reports SET created_at = created_at - ?, expires_at = ?",
        (int(seconds), now_sec() - 1),
    )


class TestHeldRefresh:
    def test_a_large_move_is_researched_and_judged(
        self, db: Any, prov: Any, monkeypatch: Any, stub_book: Any
    ) -> None:
        held(db, monkeypatch)
        off_scan(monkeypatch, quoted(0.30))
        stub_book([("0.29", "1000")], [("0.31", "1000")])
        thinks(prov, 0.10)
        calls = prov.calls
        r = cycle(db)
        assert [s.name for s in r.steps] == [
            "reconcile",
            "settlements",
            "held_refresh",
            "review",
            "exits",
            "scan",
            "entries",
        ]
        assert prov.calls == calls + 1
        assert step(r, "held_refresh").counts["refreshed"] == 1
        assert runtime_positions(db) == []  # 0.10 held against a 0.29 bid
        row = db.execute("SELECT * FROM research_reports ORDER BY id DESC").fetchone()
        assert row["purpose"] == "held_refresh" and row["market_prob_after"] == 0.3

    def test_the_new_research_can_say_hold(
        self, db: Any, prov: Any, monkeypatch: Any, stub_book: Any
    ) -> None:
        held(db, monkeypatch)
        off_scan(monkeypatch, quoted(0.30))
        stub_book([("0.29", "1000")], [("0.31", "1000")])
        cycle(db)  # still 0.6: a lower price alone never sells
        assert len(runtime_positions(db)) == 1

    @pytest.mark.parametrize(("hours", "calls"), [(2, 0), (23, 0), (25, 1)])
    def test_an_expired_report_serves_exits_for_a_day(
        self,
        db: Any,
        prov: Any,
        monkeypatch: Any,
        hours: int,
        calls: int,
    ) -> None:
        held(db, monkeypatch)
        off_scan(monkeypatch, quoted(0.50))
        age_reports(db, hours * 3600)
        before = prov.calls
        cycle(db)
        assert prov.calls - before == calls
        (row,) = build_review(db, paper=True).rows
        assert row.action not in ("REFRESH", "RESEARCH")
        if not calls:
            assert row.report_stale_reason == "expired" and "expired" in row.reason

    def test_an_expired_report_never_supports_a_buy(
        self, db: Any, monkeypatch: Any
    ) -> None:
        from test_paper_depth import req

        m, _ = held(db, monkeypatch)
        age_reports(db, 3600)
        with pytest.raises(orders.OrderRejectedError, match="expired"):
            orders.prepare_order(db, req(source="runtime", market=m, shares=10))

    def test_the_largest_move_goes_first_within_the_daily_cap(
        self, db: Any, prov: Any, monkeypatch: Any
    ) -> None:
        on(autonomy__max_entries_per_cycle=5, autonomy__max_held_refreshes_per_day=2)
        ms = [mk(i) for i in range(3)]
        markets(monkeypatch, *ms)
        cycle(db)
        assert len(runtime_positions(db)) == 3
        moved = [
            quoted(p, id=m.id, slug=m.slug, category=m.category, event_id=m.event_id)
            for m, p in zip(ms, (0.42, 0.30, 0.36), strict=True)
        ]
        off_scan(monkeypatch, *moved)
        first = db.execute("SELECT MAX(id) FROM research_reports").fetchone()[0]
        for _ in range(2):  # the cap holds over the day, not the cycle
            cycle(db)
        got = db.execute(
            "SELECT market_id FROM research_reports WHERE id > ? ORDER BY id", (first,)
        ).fetchall()
        assert [g[0] for g in got] == [ms[1].id, ms[2].id]

    def test_it_stays_inside_the_research_caps(
        self, db: Any, prov: Any, monkeypatch: Any
    ) -> None:
        held(db, monkeypatch)
        off_scan(monkeypatch, quoted(0.30))
        set_bot_setting("research.daily_limit", 1)  # used by the entry
        calls = prov.calls
        r = cycle(db)
        assert prov.calls == calls and len(runtime_positions(db)) == 1
        assert "research.daily_limit" in (step(r, "held_refresh").warning or "")

    def test_it_never_runs_an_ab_shadow(
        self, db: Any, prov: Any, monkeypatch: Any
    ) -> None:
        held(db, monkeypatch)
        off_scan(monkeypatch, quoted(0.30))
        set_bot_setting("research.ab_fraction", 1.0)
        cycle(db)
        assert not db.execute(
            "SELECT 1 FROM research_reports WHERE shadow = 1"
        ).fetchone()

    def test_autonomy_off_runs_none(self, db: Any, prov: Any, monkeypatch: Any) -> None:
        held(db, monkeypatch)
        set_bot_setting("autonomy.paper", False)
        off_scan(monkeypatch, quoted(0.30))
        calls = prov.calls
        r = cycle(db)
        assert "held_refresh" not in [s.name for s in r.steps]
        assert prov.calls == calls and len(runtime_positions(db)) == 1


class TestNoReport:
    def test_a_started_event_is_held_to_resolution(
        self, db: Any, prov: Any, monkeypatch: Any
    ) -> None:
        held(db, monkeypatch)
        started = (datetime.now(UTC) - timedelta(minutes=5)).isoformat()
        off_scan(monkeypatch, quoted(0.20, event_start=started))
        calls = prov.calls
        cycle(db)
        assert prov.calls == calls and len(runtime_positions(db)) == 1
        d = decisions(db, kind="exit")[-1]
        assert d["status"] == "skipped" and "hold to resolution" in d["reason"]
        assert auto.unreviewed(db) == []

    def _down(self, db: Any, prov: Any, monkeypatch: Any) -> None:
        held(db, monkeypatch)
        off_scan(monkeypatch, quoted(0.30), mk(5))

        def fail(subject: Any) -> Any:
            raise ConnectionError("provider down")

        monkeypatch.setattr(prov, "research", fail)

    def test_a_failure_leaves_it_unreviewed_and_unsold(
        self, db: Any, prov: Any, monkeypatch: Any
    ) -> None:
        self._down(db, prov, monkeypatch)
        r = cycle(db)
        assert step(r, "held_refresh").status == "ok"
        assert "provider down" in (step(r, "held_refresh").warning or "")
        assert len(runtime_positions(db)) == 1
        (u,) = auto.unreviewed(db)
        assert "provider down" in u.reason and now_sec() - u.since < 60
        text = run_mod.render_status(run_mod.runtime_status(db))
        assert "Unreviewed" in text and "provider down" in text

    def test_after_a_day_unreviewed_entries_stop(
        self, db: Any, prov: Any, monkeypatch: Any
    ) -> None:
        self._down(db, prov, monkeypatch)
        cycle(db)
        ctx = auto.begin_cycle(1000)
        assert auto.degraded_reason(db, ctx) is None
        real = time.time
        monkeypatch.setattr(auto, "now_sec", lambda: int(real()) + DAY + 60)
        assert "unreviewed" in (auto.degraded_reason(db, ctx) or "")
        cycle(db)  # still failing: the first time it was seen is kept
        (u,) = auto.unreviewed(db)
        assert auto.now_sec() - u.since > DAY and len(runtime_positions(db)) == 1

    def test_a_review_clears_it(self, db: Any, prov: Any, monkeypatch: Any) -> None:
        with monkeypatch.context() as m:
            self._down(db, prov, m)
            cycle(db)
        assert auto.unreviewed(db)
        off_scan(monkeypatch, quoted(0.30))
        cycle(db)
        assert auto.unreviewed(db) == []


class TestNetOfFees:
    FEE = FeeParams(0.07)

    def judge(self, fee: Any, q: float = 0.485, bid: float = 0.50) -> Any:
        return review_position(
            pos(),
            make_market(end_date=far_end(), fee=fee),
            report(
                probability_yes=q, probability_low=q - 0.05, probability_high=q + 0.05
            ),
            estimate_liquidation(book([(bid, 500)]), 100, fee=fee),
            paper=True,
            now=NOW,
        )

    def test_a_fee_that_eats_the_gain_is_not_an_exit(self) -> None:
        set_bot_setting("review.exit_edge_buffer", 0.0)
        assert self.judge(FeeParams(0.0)).action == "EXIT"
        r = self.judge(self.FEE)
        assert r.action == "REASSESS"
        assert r.net_vwap == pytest.approx(0.4825) and r.gross_vwap == 0.5
        assert r.hold_edge == pytest.approx(0.0025)

    def test_a_clear_gain_after_fees_still_exits(self) -> None:
        assert self.judge(self.FEE, q=0.40).action == "EXIT"

    def test_an_unknown_fee_is_at_most_a_reassess(self) -> None:
        r = self.judge(None, q=0.20)
        assert r.action == "REASSESS" and "fee" in r.reason
        assert r.hold_edge is None and r.gross_hold_edge == pytest.approx(-0.30)
        # Any fee only makes selling worse: a hold on gross figures is one on net.
        assert self.judge(None, q=0.70).action == "HOLD"

    def test_the_exit_backtest_sells_new_reviews_net(
        self, db: Any, monkeypatch: Any
    ) -> None:
        from pmbot.history.store import RESOLUTION, record_event

        m = quoted(0.50, fee=self.FEE)
        _runtime_position(db, monkeypatch, m)
        handle_review(parse_args(["review", "--paper", "--record"]), db, True)
        record_event(
            db,
            RESOLUTION,
            m.id,
            {
                "outcome": "yes",
                "resolved_yes": True,
                "payout_yes": 1.0,
                "closed_ts": now_sec() + 5,
            },
        )
        (e,) = db.execute(
            "SELECT payload FROM audit_log WHERE type = 'REVIEW_OBSERVATION' ORDER BY id DESC LIMIT 1"
        ).fetchall()
        net = 0.48 - 0.07 * 0.48 * 0.52
        assert json.loads(e[0])["net_vwap"] == pytest.approx(net)
        (p,), _ = load_positions(db)
        o = p.observations[-1]
        assert o.sell_price == pytest.approx(net)
        always = next(r for r in RULES if r.name == "edge<0")
        o.hold_edge = -0.1
        p.observations = [o]
        assert replay(always, p).exit_price == pytest.approx(net)
        o.sell_price = None  # an unknown fee: no price to sell at
        assert replay(always, p).exit_at is None


@pytest.mark.parametrize("state", ["kill", "degraded", "breaker"])
def test_a_valid_exit_sells_whatever_stops_the_entries(
    db: Any, prov: Any, monkeypatch: Any, state: str
) -> None:
    held(db, monkeypatch)
    off_scan(monkeypatch, quoted(0.42))
    thinks(prov, 0.10)
    if state == "kill":
        engage_kill_switch()
    elif state == "degraded":
        db.execute(
            "INSERT INTO runs (started_at, status, steps_json) VALUES (?, 'partial', '[]')",
            (now_sec(),),
        )
    else:
        db.execute("UPDATE risk_snapshots SET portfolio_value = 9999")
    cycle(db)
    assert runtime_positions(db) == []
    assert decisions(db, kind="exit")[-1]["status"] == "filled"
