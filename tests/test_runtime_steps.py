"""One refusal stays one refusal, and price limits hold (roadmap v0.11.1 §3.3, §6)."""

from __future__ import annotations

import sqlite3
import time
from dataclasses import replace
from typing import Any

import pytest

import pmbot.trading.orders as orders
from pmbot.autonomy import steps as auto
from pmbot.autonomy.reconcile import find_anomalies
from pmbot.db import now_sec, repo
from pmbot.polymarket import fresh
from pmbot.polymarket.public import MarketFetch
from pmbot.trading.ledger import create_order, record_fill
from pmbot.utils.bot_config import set_bot_setting
from pmbot.utils.locks import order_lock
from test_autonomy import (  # noqa: F401 — fixtures
    BIDS,
    _exits,
    _review,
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
from test_history import output

# ruff: noqa: F811


def sure(prov: Any) -> None:
    prov.out = output(probability_yes=0.7, probability_low=0.62, probability_high=0.78)


def entries(r: Any) -> Any:
    return next(s for s in r.steps if s.name == "entries")


def between(monkeypatch: Any, *moves: Any) -> list[Any]:
    """Run moves[i] just before the i-th prepare; returns the requests seen."""
    real, seen = auto.prepare_order, []

    def prepare(d: Any, r: Any) -> Any:
        if len(seen) < len(moves) and moves[len(seen)]:
            moves[len(seen)]()
        seen.append(r)
        return real(d, r)

    monkeypatch.setattr(auto, "prepare_order", prepare)
    return seen


class TestPriceLimit:
    def test_an_entry_at_the_mandate_cap_fills(
        self, db: Any, prov: Any, monkeypatch: Any
    ) -> None:
        sure(prov)
        on()
        markets(monkeypatch, mk(1))
        cycle(db)
        (d,) = decisions(db)
        assert d["status"] == "filled", d["reason"]
        (o,) = db.execute("SELECT * FROM orders").fetchall()
        assert o["limit_price"] == 0.52 and 99 < o["filled_shares"] * 0.52 <= 100

    def test_one_tick_up_is_decided_again(
        self, db: Any, prov: Any, monkeypatch: Any, stub_book: Any
    ) -> None:
        sure(prov)
        on()
        markets(monkeypatch, mk(1))
        up = lambda: stub_book([("0.49", "1000")], [("0.53", "100000")])  # noqa: E731
        seen = between(monkeypatch, up)
        cycle(db)
        (d,) = decisions(db)
        assert d["status"] == "filled" and d["decision_vwap"] == 0.53
        assert [r.limit_price for r in seen] == [0.52, 0.53]
        assert seen[1].shares < seen[0].shares and d["shares"] == seen[1].shares

    def test_a_thinner_book_is_decided_again(
        self, db: Any, prov: Any, monkeypatch: Any, stub_book: Any
    ) -> None:
        sure(prov)
        on()
        markets(monkeypatch, mk(1))
        thin = lambda: stub_book(  # noqa: E731
            BIDS, [("0.52", "20"), ("0.53", "100000")]
        )
        between(monkeypatch, thin)
        cycle(db)
        (d,) = decisions(db)
        (o,) = db.execute("SELECT * FROM orders").fetchall()
        assert d["status"] == "filled" and o["limit_price"] == 0.53
        assert o["filled_shares"] == o["requested_shares"]

    def test_three_cents_up_is_refused_and_tried_next_cycle(
        self, db: Any, prov: Any, monkeypatch: Any, stub_book: Any
    ) -> None:
        sure(prov)
        on()
        markets(monkeypatch, mk(1))
        up = lambda: stub_book([("0.51", "1000")], [("0.55", "100000")])  # noqa: E731
        between(monkeypatch, up)
        cycle(db)
        (d,) = decisions(db)
        assert d["status"] == "rejected" and d["retryable"] == 1
        assert "max_entry_slippage" in d["reason"]
        cycle(db)
        assert decisions(db)[-1]["status"] == "filled"

    def test_no_buy_fills_above_its_limit(
        self, db: Any, prov: Any, monkeypatch: Any, stub_book: Any
    ) -> None:
        sure(prov)
        on(autonomy__max_entries_per_cycle=5)
        markets(monkeypatch, *(mk(i) for i in range(4)))
        books = [
            [("0.52", "30"), ("0.53", "40"), ("0.54", "5000")],
            [("0.51", "10"), ("0.54", "5000")],
            [("0.53", "5"), ("0.54", "5"), ("0.56", "5000")],
        ]
        between(
            monkeypatch,
            *(lambda b=b: stub_book(BIDS, b) for b in books * 3),
        )
        cycle(db)
        rows = db.execute(
            "SELECT o.limit_price, f.price FROM fills f JOIN orders o ON o.id = f.order_ref"
        ).fetchall()
        assert rows and all(r["price"] <= r["limit_price"] + 1e-9 for r in rows)


class TestRefusals:
    def test_one_failed_book_stops_one_entry(self, db: Any, monkeypatch: Any) -> None:
        on(autonomy__max_entries_per_cycle=5)
        markets(monkeypatch, mk(1), mk(2), mk(3))
        real, calls = orders.fetch_order_book, []

        def flaky(asset: str) -> Any:
            calls.append(asset)
            if len(calls) == 1:
                raise ConnectionError("book down")
            return real(asset)

        monkeypatch.setattr(orders, "fetch_order_book", flaky)
        r = cycle(db)
        assert entries(r).status == "ok"
        ds = decisions(db)
        assert [d["status"] for d in ds].count("filled") == 2
        (bad,) = [d for d in ds if d["status"] == "rejected"]
        assert bad["retryable"] == 1 and "book down" in bad["reason"]

    def test_a_transport_error_in_the_commit_fails_the_step(
        self, db: Any, monkeypatch: Any
    ) -> None:
        on()
        markets(monkeypatch, mk(1), mk(2))
        calls = []

        def commit(*a: Any, **k: Any) -> Any:
            calls.append(1)
            raise ConnectionError("impossible")

        monkeypatch.setattr(auto, "commit_prepared", commit)
        r = cycle(db)
        assert entries(r).status == "failed" and len(calls) == 1
        assert decisions(db) == []

    def test_a_bug_fails_the_step_and_a_database_error_the_cycle(
        self, db: Any, monkeypatch: Any
    ) -> None:
        on()
        markets(monkeypatch, mk(1))
        errors = [TypeError("a bug"), sqlite3.OperationalError("disk I/O error")]

        def broken(*a: Any, **k: Any) -> Any:
            raise errors[0]

        monkeypatch.setattr(orders, "refresh_risk_snapshot", broken)
        assert entries(cycle(db)).status == "failed"
        db.execute("DELETE FROM runs")  # not degraded by the first cycle
        errors.pop(0)
        with pytest.raises(sqlite3.OperationalError):
            cycle(db)
        assert decisions(db) == []

    def _break(self, cause: str, monkeypatch: Any, stub_book: Any) -> Any:
        """Break every prepare or commit for `cause`; returns the repair."""
        if cause == "market":
            real = fresh.fetcher
            n = [0]

            def fail(ids: Any) -> Any:
                n[0] += 1
                # The entries step's own read works; prepare's does not.
                return real(ids) if n[0] % 2 else MarketFetch({}, ids, "Timeout: slow")

            monkeypatch.setattr(fresh, "fetcher", fail)
            return lambda: monkeypatch.setattr(fresh, "fetcher", real)
        if cause == "book":
            real_book = orders.fetch_order_book

            def no_book(a: str) -> Any:
                raise TimeoutError("slow")

            monkeypatch.setattr(orders, "fetch_order_book", no_book)
            return lambda: monkeypatch.setattr(orders, "fetch_order_book", real_book)
        if cause == "value":
            real_risk = orders.refresh_risk_snapshot

            def unknown(*a: Any) -> Any:
                raise repo.AccountUnknownError("the paper account's value is unknown")

            monkeypatch.setattr(orders, "refresh_risk_snapshot", unknown)
            return lambda: monkeypatch.setattr(
                orders, "refresh_risk_snapshot", real_risk
            )
        if cause == "fees":
            from pmbot.polymarket import clob_fees
            from pmbot.trading import ai_policy

            real_fees = ai_policy.check_fee_schedule
            monkeypatch.setattr(
                ai_policy,
                "check_fee_schedule",
                lambda m: clob_fees.FeeCheck("clob_unavailable", m.fee, None, "down"),
            )
            return lambda: monkeypatch.setattr(
                ai_policy, "check_fee_schedule", real_fees
            )
        if cause == "old":
            real_prepare = auto.prepare_order
            monkeypatch.setattr(
                auto,
                "prepare_order",
                lambda d, r: replace(real_prepare(d, r), fetched_at=time.time() - 60),
            )
            return lambda: monkeypatch.setattr(auto, "prepare_order", real_prepare)
        if cause == "lock":
            monkeypatch.setattr(orders, "BUY_LOCK_WAIT", 0.02)
            lock = order_lock(1)
            lock.__enter__()
            return lambda: lock.__exit__(None, None, None)
        assert cause == "busy"
        from pmbot.trading import ledger

        real_atomic = orders.atomic

        def busy(d: Any) -> Any:
            raise ledger.DatabaseBusyError("database is locked")

        monkeypatch.setattr(orders, "atomic", busy)
        return lambda: monkeypatch.setattr(orders, "atomic", real_atomic)

    CAUSES = ("market", "book", "value", "fees", "old", "lock", "busy")

    @pytest.fixture
    def one(self, db: Any, monkeypatch: Any) -> Any:
        """One market, researched already: a cycle then reads it once to list
        the entry and once in prepare."""
        on()
        markets(monkeypatch, mk(1))
        set_bot_setting("autonomy.max_entries_per_cycle", 0)
        cycle(db)
        set_bot_setting("autonomy.max_entries_per_cycle", 2)
        db.execute("DELETE FROM autonomy_decisions")
        return db

    @pytest.mark.parametrize("cause", CAUSES)
    def test_a_retryable_cause_fills_on_the_next_clean_cycle(
        self, one: Any, monkeypatch: Any, stub_book: Any, cause: str
    ) -> None:
        repair = self._break(cause, monkeypatch, stub_book)
        r = cycle(one)
        repair()
        (d,) = decisions(one)
        assert entries(r).status == "ok"
        assert (d["status"], d["retryable"], d["blocked"]) == ("rejected", 1, 0)
        cycle(one)
        assert decisions(one)[-1]["status"] == "filled"

    @pytest.mark.parametrize("cause", CAUSES)
    def test_the_third_refusal_is_final(
        self, one: Any, monkeypatch: Any, stub_book: Any, cause: str
    ) -> None:
        repair = self._break(cause, monkeypatch, stub_book)
        for _ in range(3):
            cycle(one)
        repair()
        cycle(one)
        ds = decisions(one)
        assert [d["retryable"] for d in ds] == [1, 1, 0]
        assert auto.quota_problem(one, ds[0]["run_id"]) is None
        assert runtime_positions(one) == []

    def test_a_policy_refusal_is_final(self, one: Any, monkeypatch: Any) -> None:
        from pmbot.polymarket import clob_fees
        from pmbot.trading import ai_policy

        monkeypatch.setattr(
            ai_policy,
            "check_fee_schedule",
            lambda m: clob_fees.FeeCheck("mismatch", m.fee, None, "differs"),
        )
        cycle(one)
        cycle(one)
        (d,) = decisions(one)
        assert d["status"] == "rejected" and not d["retryable"]

    def test_a_tripped_breaker_keeps_the_report(
        self, one: Any, monkeypatch: Any
    ) -> None:
        one.execute(
            "UPDATE risk_snapshots SET portfolio_value = 5000 WHERE mode = 'paper'"
        )
        r = cycle(one)
        (d,) = decisions(one)
        assert d["blocked"] == 1 and "breaker" in d["reason"].lower()
        assert "breaker" in (entries(r).warning or "").lower()

    def test_a_failed_read_refuses_a_sell_and_not_the_step(
        self, db: Any, monkeypatch: Any
    ) -> None:
        p = _runtime_position(db, monkeypatch)

        def no_book(a: str) -> Any:
            raise TimeoutError("slow")

        monkeypatch.setattr(orders, "fetch_order_book", no_book)
        assert _exits(db, [_review(p, "EXIT")])["rejected"] == 1
        (d,) = decisions(db, kind="exit")
        assert "slow" in d["reason"]


class TestBookAge:
    def test_a_quiet_book_can_be_sold_into(self, db: Any, monkeypatch: Any) -> None:
        p = _runtime_position(db, monkeypatch)
        real = orders.fetch_order_book
        monkeypatch.setattr(
            orders,
            "fetch_order_book",
            lambda a: replace(real(a), timestamp=time.time() - 300),
        )
        assert _exits(db, [_review(p, "EXIT")])["exits"] == 1

    def test_review_shows_when_the_book_was_fetched(
        self, db: Any, monkeypatch: Any
    ) -> None:
        from pmbot.commands import review

        _runtime_position(db, monkeypatch)
        real = review.fetch_order_book
        old = time.time() - 300
        monkeypatch.setattr(
            review, "fetch_order_book", lambda a: replace(real(a), timestamp=old)
        )
        (row,) = review.build_review(db, paper=True).rows
        assert row.book_at is not None and row.book_at >= now_sec() - 5
        assert row.last_change_at == old


def test_a_second_passing_inside_a_fill_is_no_anomaly(
    db: Any, monkeypatch: Any
) -> None:
    ref = create_order(
        db,
        {
            "market_id": "m",
            "asset_id": "a",
            "side": "yes",
            "action": "buy",
            "order_type": "limit",
            "requested_shares": 10,
            "bound": 0.5,
            "mode": "paper",
            "source": "runtime",
            "status": "filled",
        },
    )
    ts = now_sec()
    monkeypatch.setattr(repo, "now_sec", lambda: ts + 1)
    record_fill(
        db,
        ref,
        fill_id="f",
        shares=10,
        price=0.5,
        price_source="paper_book",
        timestamp=ts,
    )
    (p,) = db.execute("SELECT * FROM positions").fetchall()
    assert p["opened_at"] == ts and find_anomalies(db) == []
    # Linked fills count whatever their time.
    db.execute("UPDATE positions SET opened_at = ?", (ts + 5,))
    assert find_anomalies(db) == []
