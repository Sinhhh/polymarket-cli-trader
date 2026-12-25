"""Settlement: the real payout, booked once (roadmap v0.11.1 §2)."""

from __future__ import annotations

import json
import signal
import subprocess
import sys
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from conftest import make_market
from pmbot.autonomy.reconcile import find_anomalies, reconcile
from pmbot.db import create_db, start_of_utc_day
from pmbot.db import repo as repo_mod
from pmbot.db.repo import realized_pnl_today, unresolved_edge_markets
from pmbot.eval import settle
from pmbot.eval.calibration import compute_calibration
from pmbot.eval.settle import payout_reading, sync_settlements
from pmbot.history import store
from pmbot.history.store import events
from pmbot.polymarket.public import MarketFetch
from pmbot.polymarket.types import PmOutcome
from pmbot.trading import ledger
from pmbot.trading.bankroll import paper_balance
from pmbot.trading.ledger import SettleRefusedError, atomic, settle_position
from pmbot.trading.orders import execute_order
from test_paper_depth import req

HOUR = 3600


def market(yes: float | None, no: float | None, **over: Any) -> Any:
    over.setdefault("closed", True)
    over.setdefault("resolution_status", "resolved")
    return make_market(
        yes=PmOutcome("Yes", "yes-asset", yes),
        no=PmOutcome("No", "no-asset", no),
        **over,
    )


@pytest.fixture
def book(stub_book: Any) -> None:
    stub_book([("0.48", "1000")], [("0.52", "1000")])


@pytest.fixture
def db(book: None) -> Any:
    return create_db(":memory:")


@pytest.fixture
def serve(monkeypatch: pytest.MonkeyPatch) -> Callable[..., None]:
    def install(m: Any, error: str | None = None) -> None:
        monkeypatch.setattr(
            settle,
            "fetch_markets_by_ids",
            lambda ids, *, closed: MarketFetch(
                markets={m.id: m} if m else {}, error=error
            ),
        )

    return install


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> Callable[[float], None]:
    t0 = start_of_utc_day() + 60

    def at(hours: float) -> None:
        now = int(t0 + hours * HOUR)
        for mod in (settle, ledger, repo_mod):
            monkeypatch.setattr(mod, "now_sec", lambda: now)

    at(0)
    return at


def hold(db: Any, side: str = "yes", shares: float = 100) -> int:
    execute_order(db, req(shares=shares, side=side))
    return int(db.execute("SELECT MAX(id) FROM positions").fetchone()[0])


def audits(db: Any, type_: str) -> list[dict[str, Any]]:
    return [
        json.loads(r[0])
        for r in db.execute("SELECT payload FROM audit_log WHERE type = ?", (type_,))
    ]


def assert_one_settlement_per_settled_position(db: Any) -> None:
    settled = {
        r[0] for r in db.execute("SELECT id FROM positions WHERE status = 'settled'")
    }
    assert {r[0] for r in db.execute("SELECT position_id FROM settlements")} == settled


@pytest.mark.parametrize(
    ("m", "reading"),
    [
        (market(1, 0), 1.0),
        (market(0.9995, 0.0005), 1.0),
        (market(0, 1), 0.0),
        (market(0.5, 0.5), "split"),
        (market(0.41, 0.59), "unclear"),
        (market(0.99, 0.01), "unclear"),
        (market(1, None), "unclear"),
        (market(1, 0, resolution_status=None), "wait"),
        (
            market(1, 0, resolution_status=None, uma_resolution_status="disputed"),
            "wait",
        ),
        (market(1, 0, closed=False), "wait"),
    ],
)
def test_reading(m: Any, reading: Any) -> None:
    assert payout_reading(m) == reading


class TestOnce:
    def test_a_win_books_its_row_event_and_cash(self, db: Any, serve: Any) -> None:
        pid = hold(db)
        serve(market(1, 0))
        s = sync_settlements(db)
        assert (s.positions_settled, s.realized_pnl) == (1, pytest.approx(48))
        row = dict(db.execute("SELECT * FROM settlements").fetchone())
        assert (row["position_id"], row["payout_yes"], row["pnl"]) == (
            pid,
            1,
            pytest.approx(48),
        )
        assert (row["shares"], row["verification"], row["source"]) == (
            100,
            "verified",
            "settle",
        )
        assert paper_balance(db).cash == pytest.approx(1048)
        assert find_anomalies(db) == []

    def test_two_interleaved_settlements_book_it_once(
        self, tmp_path: Path, book: None, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        a, b = create_db(str(tmp_path / "bot.db")), create_db(str(tmp_path / "bot.db"))
        hold(a)
        m = market(1, 0)
        inner: list[Any] = []

        def fetch(ids: list[str], *, closed: bool) -> MarketFetch:
            if not inner:  # `settle` runs while the runtime waits for Gamma
                inner.append(None)
                inner[0] = sync_settlements(b)
            return MarketFetch(markets={m.id: m})

        monkeypatch.setattr(settle, "fetch_markets_by_ids", fetch)
        outer = sync_settlements(a)
        assert (inner[0].positions_settled, outer.positions_settled) == (1, 0)
        assert outer.already_settled == 1
        assert realized_pnl_today(a, True) == pytest.approx(48)
        assert len(audits(a, "SETTLED")) == 1
        assert_one_settlement_per_settled_position(a)

    def test_shares_sold_during_the_fetch_are_not_settled(
        self, db: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        hold(db)
        m = market(1, 0)

        def fetch(ids: list[str], *, closed: bool) -> MarketFetch:
            execute_order(db, req(shares=40, action="sell"))  # 40 × −0.04
            return MarketFetch(markets={m.id: m})

        monkeypatch.setattr(settle, "fetch_markets_by_ids", fetch)
        s = sync_settlements(db)
        assert s.realized_pnl == pytest.approx(60 * 0.48 - 40 * 0.04)
        assert find_anomalies(db) == []

    def test_a_position_update_that_changes_nothing_undoes_the_row(
        self, db: Any
    ) -> None:
        pid = hold(db)
        db.execute(
            "CREATE TRIGGER t BEFORE UPDATE OF status ON positions BEGIN SELECT RAISE(IGNORE); END"
        )
        with pytest.raises(SettleRefusedError):
            settle_position(db, pid, 1.0)
        assert not db.execute("SELECT 1 FROM settlements").fetchone()
        assert audits(db, "SETTLED") == []

    def test_refused_inside_an_open_transaction(self, db: Any) -> None:
        pid = hold(db)
        with atomic(db), pytest.raises(RuntimeError, match="transaction"):
            settle_position(db, pid, 1.0)
        assert db.execute("SELECT status FROM positions").fetchone()[0] == "open"

    def test_a_row_for_an_open_position_is_an_anomaly(
        self, db: Any, serve: Any
    ) -> None:
        pid = hold(db)
        db.execute(
            "INSERT INTO settlements (position_id, market_id, payout_yes, verification, shares, source)"
            " VALUES (?, '501', 1, 'verified', 100, 'settle')",
            (pid,),
        )
        serve(market(1, 0))
        assert sync_settlements(db).positions_settled == 0
        assert [a.kind for a in find_anomalies(db)] == [
            "settlement_without_position_update"
        ]

    @pytest.mark.parametrize("n", range(1, 9))
    def test_kill_9_between_any_two_statements(
        self, tmp_path: Path, book: None, n: int
    ) -> None:
        path = str(tmp_path / "bot.db")
        hold(create_db(path))
        script = f"""
import os, signal
from pmbot.db import create_db
from pmbot.trading.ledger import settle_position
db = create_db({path!r})
left = [{n}]
def step(sql):
    left[0] -= 1
    if left[0] == 0:
        os.kill(os.getpid(), signal.SIGKILL)
db.set_trace_callback(step)
settle_position(db, 1, 1.0)
db.set_trace_callback(None)
"""
        p = subprocess.run(
            [sys.executable, "-c", script], capture_output=True, timeout=60
        )
        assert p.returncode in (0, -signal.SIGKILL), p.stderr.decode()
        db = create_db(path)
        assert_one_settlement_per_settled_position(db)
        assert find_anomalies(db) == []
        if p.returncode == 0:
            assert n > 6, "the crash points must cover the whole transaction"
            assert db.execute("SELECT status FROM positions").fetchone()[0] == "settled"


class TestSplit:
    def split_at(self, db: Any, clock: Any, hours: float) -> int:
        clock(hours)
        return sync_settlements(db).positions_settled

    @pytest.mark.parametrize("side", ["yes", "no"])
    def test_pays_half_a_dollar_on_the_second_reading_a_day_later(
        self, db: Any, serve: Any, clock: Any, side: str
    ) -> None:
        hold(db, side)
        serve(market(0.5, 0.5))
        assert self.split_at(db, clock, 0) == 0
        assert self.split_at(db, clock, 23 + 59 / 60) == 0
        cash = paper_balance(db).cash
        assert self.split_at(db, clock, 24) == 1
        assert paper_balance(db).cash == pytest.approx(cash + 50)
        assert db.execute("SELECT payout_yes FROM settlements").fetchone()[0] == 0.5
        assert db.execute("SELECT settled_outcome FROM positions").fetchone()[0] == 0.5
        assert not db.execute("SELECT 1 FROM resolution_observations").fetchone()
        [e] = events(db, store.RESOLUTION)
        p = e["payload"]
        assert (p["outcome"], p["yes_won"], p["payout_yes"]) == ("SPLIT", None, 0.5)
        assert find_anomalies(db) == []

    def test_one_reading_long_ago_is_not_enough(
        self, db: Any, serve: Any, clock: Any
    ) -> None:
        hold(db)
        serve(market(0.5, 0.5))
        assert self.split_at(db, clock, 100) == 0

    def test_another_reading_between_starts_the_day_again(
        self, db: Any, serve: Any, clock: Any
    ) -> None:
        hold(db)
        serve(market(0.5, 0.5))
        self.split_at(db, clock, 0)
        serve(market(0.41, 0.59))
        self.split_at(db, clock, 10)
        serve(market(0.5, 0.5))
        assert self.split_at(db, clock, 20) == 0
        assert self.split_at(db, clock, 43) == 0
        assert self.split_at(db, clock, 44) == 1

    def test_no_longer_verified_forgets_the_reading(
        self, db: Any, serve: Any, clock: Any
    ) -> None:
        hold(db)
        serve(market(0.5, 0.5))
        self.split_at(db, clock, 0)
        serve(market(0.5, 0.5, resolution_status=None))
        self.split_at(db, clock, 10)
        assert not db.execute("SELECT 1 FROM resolution_observations").fetchone()

    def test_a_failed_fetch_changes_nothing(
        self, db: Any, serve: Any, clock: Any
    ) -> None:
        hold(db)
        serve(market(0.5, 0.5))
        self.split_at(db, clock, 0)
        serve(None, error="timeout")
        with pytest.raises(RuntimeError):
            self.split_at(db, clock, 12)
        serve(None)
        assert self.split_at(db, clock, 13) == 0
        serve(market(0.5, 0.5))
        assert self.split_at(db, clock, 24) == 1

    def test_a_clock_moved_back_starts_again(
        self, db: Any, serve: Any, clock: Any
    ) -> None:
        hold(db)
        serve(market(0.5, 0.5))
        self.split_at(db, clock, 30)
        self.split_at(db, clock, 0)
        r = db.execute(
            "SELECT first_seen_at, last_seen_at, seen_count FROM resolution_observations"
        ).fetchone()
        assert r[0] == r[1] and r[2] == 1

    def test_it_is_money_and_daily_loss_but_not_a_forecast(self, db: Any) -> None:
        pid = hold(db)
        db.execute(
            "UPDATE positions SET model_prob_at_entry = 0.6, market_prob_at_entry = 0.5"
        )
        settle_position(db, pid, 0.5)
        assert realized_pnl_today(db, True) == pytest.approx(-2)
        cal = compute_calibration(db, True)
        assert (cal.n, cal.splits, cal.brier_model) == (0, 1, None)
        assert cal.realized_pnl == pytest.approx(-2)


class TestUnclear:
    def test_alerted_once_at_72_hours_and_never_settled(
        self, db: Any, serve: Any, clock: Any
    ) -> None:
        hold(db)
        for hours, prices, alerts in [
            (0, (0.41, 0.59), 0),
            (71.9, (0.61, 0.39), 0),  # another unclear price does not restart it
            (80, (0.41, 0.59), 1),
            (90, (0.41, 0.59), 1),
        ]:
            clock(hours)
            serve(market(*prices))
            assert sync_settlements(db).positions_settled == 0
            assert len(audits(db, "SETTLEMENT_UNCLEAR")) == alerts, hours
        assert db.execute("SELECT status FROM positions").fetchone()[0] == "open"
        serve(market(0, 1))
        assert sync_settlements(db).positions_settled == 1
        assert not db.execute("SELECT 1 FROM resolution_observations").fetchone()

    @pytest.mark.parametrize("uma", [None, "proposed", "disputed"])
    def test_unverified_books_nothing(
        self, db: Any, serve: Any, uma: str | None
    ) -> None:
        hold(db)
        serve(market(1, 0, resolution_status=None, uma_resolution_status=uma))
        assert sync_settlements(db).positions_settled == 0
        assert not db.execute("SELECT 1 FROM settlements").fetchone()


class TestConflict:
    def test_another_payout_later_is_an_anomaly_and_changes_nothing(
        self, db: Any, serve: Any
    ) -> None:
        hold(db)
        serve(market(1, 0))
        sync_settlements(db)
        cash = paper_balance(db).cash
        hold(db, "no")  # keeps the market in the list settlement checks
        serve(market(0, 1))
        for _ in range(2):
            assert sync_settlements(db).positions_settled == 0
        assert len(audits(db, "RESOLUTION_CONFLICT")) == 1
        assert "resolution_conflict" in [a.kind for a in find_anomalies(db)]
        assert db.execute("SELECT payout_yes FROM settlements").fetchone()[0] == 1
        assert paper_balance(db).cash == pytest.approx(cash - 52)
        serve(market(1, 0))  # Gamma agrees again: settled, and the anomaly ends
        assert sync_settlements(db).positions_settled == 1
        assert find_anomalies(db) == []


class TestReconcile:
    def test_a_doubled_settlement_is_found(self, db: Any) -> None:
        pid = hold(db)
        settle_position(db, pid, 1.0)
        assert find_anomalies(db) == []
        db.execute("UPDATE positions SET realized_pnl = realized_pnl * 2")
        [a] = find_anomalies(db)
        assert (a.kind, a.position_id, a.blocks_entries) == (
            "realized_pnl_mismatch",
            pid,
            True,
        )

    def test_a_closed_position_is_checked_too(self, db: Any) -> None:
        hold(db)
        execute_order(db, req(shares=100, action="sell"))
        assert find_anomalies(db) == []
        db.execute("UPDATE positions SET realized_pnl = 7")
        assert [a.kind for a in find_anomalies(db)] == ["realized_pnl_mismatch"]

    def test_settled_without_a_row(self, db: Any) -> None:
        pid = hold(db)
        settle_position(db, pid, 1.0)
        db.execute("DELETE FROM settlements")
        assert [a.kind for a in find_anomalies(db)] == ["position_without_settlement"]

    @pytest.mark.parametrize("paper", [1, 0])
    def test_an_unmapped_legacy_position_blocks_only_on_paper(
        self, db: Any, paper: int
    ) -> None:
        db.execute(
            "INSERT INTO positions (id, market_id, asset_id, side, shares, avg_price, paper, status, opened_at)"
            " VALUES (9, 'x', 'a', 'yes', 1, 0.5, ?, 'settled', 0)",
            (paper,),
        )
        db.execute("INSERT OR REPLACE INTO meta VALUES ('legacy_unmapped', '[9]')")
        [a] = reconcile(db).anomalies
        assert (a.kind, a.blocks_entries) == ("legacy_unmapped", bool(paper))


class TestSplitReaders:
    @pytest.fixture
    def split(self, db: Any) -> Any:
        payload = {
            "outcome": "SPLIT",
            "yes_won": None,
            "payout_yes": 0.5,
            "closed_ts": 2_000_000_000,
        }
        store.record_event(db, store.RESOLUTION, "501", payload)
        return db

    def test_a_forecast_is_neither_scored_nor_waiting(self, split: Any) -> None:
        from pmbot.eval.forecast import evaluate_forecasts, load_forecasts

        split.execute(
            "INSERT INTO research_reports (market_id, question, provider, model, model_prob, confidence,"
            " market_prob_at, created_at, expires_at) VALUES"
            " ('501', 'q', 'p', 'm', 0.6, 'high', 0.5, strftime('%s','now') - 60, 0)"
        )
        # A price seen before the split was verified must not score it either.
        split.execute(
            "INSERT INTO edge_history (market_id, timestamp, model_prob, market_prob, edge, confidence,"
            " question, resolved_outcome, resolved_at) VALUES ('501', 1, 0.6, 0.5, 0.1, 'high', 'q', 1, 2)"
        )
        assert [r.status for r in load_forecasts(split)] == ["split"]
        o = evaluate_forecasts(split, days=1).overview
        assert (o.resolved, o.unresolved, o.excluded_split) == (0, 0, 1)

    def test_a_shadow_position_closes_at_half(self, split: Any) -> None:
        from pmbot.history.shadow import shadow_positions, summarize

        store.record_event(
            split,
            store.SHADOW_OPEN,
            "501",
            {
                "opened_at": 1,
                "market_id": "501",
                "side": "no",
                "shares": 10,
                "entry_vwap": 0.4,
                "cost": 4,
            },
        )
        [p] = shadow_positions(split)
        assert not p.open and p.pnl == pytest.approx(1)
        assert summarize([p]).resolved == 1

    def test_the_replays_pay_half(self) -> None:
        from pmbot.eval.exits import Position
        from pmbot.eval.kelly import Bet

        bet = Bet("p", 1, "501", None, 0, "no", 10, 4, 0.4, 100, False, payout_yes=0.5)
        assert bet.pnl == pytest.approx(1)
        pos = Position("paper", 1, "501", None, "yes", 10, 0.4, [], 0.5, 1)
        assert pos.hold_pnl == pytest.approx(1)


def test_a_split_market_is_not_asked_about_again(
    db: Any, serve: Any, clock: Any
) -> None:
    db.execute(
        "INSERT INTO edge_history (market_id, timestamp, model_prob, market_prob, edge, confidence, question)"
        " VALUES ('501', 1, 0.6, 0.5, 0.1, 'high', 'q')"
    )
    serve(market(0.5, 0.5))
    sync_settlements(db)
    assert unresolved_edge_markets(db)
    clock(24)
    sync_settlements(db)
    assert unresolved_edge_markets(db) == []
    assert db.execute("SELECT resolved_outcome FROM edge_history").fetchone()[0] is None
