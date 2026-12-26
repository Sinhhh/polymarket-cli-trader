"""`pmbot evidence`: the one read of the P3 plan (roadmap v0.11.7 part B). Every
ledger here is made up."""

from __future__ import annotations

import hashlib
import json
import os
import random
import re
from concurrent.futures import ProcessPoolExecutor
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

from conftest import move_home
from pmbot.autonomy import evidence as ev
from pmbot.cli.json_out import to_json
from pmbot.cli.parse_args import parse_args
from pmbot.commands import evidence as cmd
from pmbot.commands.run import LockHeldError, runtime_lock
from pmbot.db import create_db
from pmbot.db.repo import audit
from pmbot.eval.clusters import bootstrap_interval
from pmbot.trading.bankroll import paper_balance

DAY = 86_400
T0 = 1_800_000_000 // DAY * DAY + 10 * 3600  # an epoch start at 10:00 UTC
MIDNIGHT = T0 - 10 * 3600
HASH = "c" * 64
SMALL = ev.Plan(
    strategy="v4.1",
    events=3,
    min_days=2,
    max_days=10,
    settle_days=3,
    level=0.96,
    draws=200,
    seed=0,
    min_return=0.03,
    max_drawdown=0.2,
    holdout=5,
    max_epochs=2,
)
ROOT = Path(__file__).parents[1]


def ids(n: int, held: bool, plan: ev.Plan = SMALL) -> list[str]:
    """The first n event ids that are (not) in the holdout."""
    out, i = [], 0
    while len(out) < n:
        if ev.in_holdout(str(i), plan) == held:
            out.append(str(i))
        i += 1
    return out


@pytest.fixture
def db(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Any:
    move_home(monkeypatch, tmp_path)
    monkeypatch.setitem(ev.PLANS, HASH, SMALL)
    return create_db(str(tmp_path / "polymarket-bot.db"))


def clock(monkeypatch: pytest.MonkeyPatch, t: float) -> None:
    monkeypatch.setattr(cmd, "now_sec", lambda: int(t))


def epoch(db: Any, plan: str | None = HASH, start: int = T0, **over: Any) -> int:
    values = {
        "strategy_version": "v4.0",
        "autonomy.evidence_plan": plan,
        "autonomy.max_entries_per_day": 2,
    }
    cur = db.execute(
        """INSERT INTO autonomy_epochs (started_at, settings_hash, settings_json, bankroll, cash, inventory_json, ended_at, end_reason)
           VALUES (?, 'h', ?, 1500, 1500, '[]', ?, ?)""",
        (start, json.dumps(values), over.get("ended"), over.get("reason")),
    )
    return int(cur.lastrowid)


def bet(
    db: Any,
    event: str | None,
    buys: list[tuple[float, ...]],
    sells: list[tuple[float, ...]] | None = None,
    settle: tuple[float, float] | None = None,
    **over: Any,
) -> int:
    """One position, booked as the ledger books it. Times are days after T0, each
    trade is (day, shares, price, fee); settle is (day, payout of the side held)."""
    e, side = over.get("epoch", 1), over.get("side", "yes")
    pid = db.execute("SELECT COALESCE(MAX(id), 0) + 1 FROM positions").fetchone()[0]
    market = over.get("market", f"m{pid}")
    trades = [("buy", *b) for b in buys] + [("sell", *s) for s in sells or []]
    at = lambda d: int(T0 + d * DAY)  # noqa: E731
    held = sum(t[2] * (1 if t[0] == "buy" else -1) for t in trades)
    cash = sum(t[2] * t[3] * (-1 if t[0] == "buy" else 1) for t in trades)
    paid = sum(b[1] * b[2] for b in buys)
    avg = paid / sum(b[1] for b in buys)
    fees = [t[4] for t in trades]
    status, closed = "open", None
    realized = sum(s[1] * (s[2] - avg) for s in sells or []) if sells else None
    if held < 1e-6:
        status, closed, realized = "closed", at(max(t[1] for t in trades)), cash
    elif settle:
        status, closed, realized = (
            "settled",
            at(settle[0]),
            cash + held * settle[1],
        )
    db.execute(
        """INSERT INTO positions (id, market_id, slug, category, event_id, asset_id, side, shares, avg_price, paper, status,
             opened_at, closed_at, realized_pnl, model_prob_at_entry, market_prob_at_entry, fees, fees_unknown, source, epoch_id)
           VALUES (?, ?, ?, ?, ?, 'a', ?, ?, ?, 1, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
        (
            pid,
            market,
            market,
            over.get("category", "Politics"),
            event,
            side,
            0 if status == "closed" else held,
            avg,
            status,
            at(buys[0][0]),
            closed,
            realized,
            over.get("model", 0.6),
            over.get("price", 0.5),
            sum(f or 0 for f in fees),
            int(None in fees),
            over.get("source", "runtime"),
            e,
        ),
    )
    for action, day, shares, price, fee in trades:
        ref = db.execute(
            """INSERT INTO orders (intent_id, market_id, event_id, asset_id, side, action, order_type, requested_shares, bound,
                 filled_shares, status, mode, source, created_at, updated_at)
               VALUES (hex(randomblob(8)), ?, ?, 'a', ?, ?, 'market', ?, 1, ?, 'filled', 'paper', 'runtime', ?, ?)""",
            (market, event, side, action, shares, shares, at(day), at(day)),
        ).lastrowid
        db.execute(
            """INSERT INTO fills (fill_id, order_ref, shares, price, fee, fee_source, price_source, mode, timestamp, position_id)
               VALUES (hex(randomblob(8)), ?, ?, ?, ?, ?, 'book', 'paper', ?, ?)""",
            (
                ref,
                shares,
                price,
                fee,
                "unknown" if fee is None else "estimated",
                at(day),
                pid,
            ),
        )
    if status == "settled":
        assert settle
        db.execute(
            """INSERT INTO settlements (position_id, market_id, payout_yes, verification, settled_at, shares, pnl, source)
               VALUES (?, ?, ?, 'verified', ?, ?, ?, 'settle')""",
            (
                pid,
                market,
                settle[1] if side == "yes" else 1 - settle[1],
                at(settle[0]),
                held,
                realized,
            ),
        )
    return pid


def snapshot(db: Any, day: float, drawdown: float, **over: Any) -> None:
    db.execute(
        "INSERT INTO risk_snapshots (timestamp, drawdown_current, mode, valuation) VALUES (?, ?, ?, ?)",
        (
            int(T0 + day * DAY),
            drawdown,
            over.get("mode", "paper"),
            over.get("valuation", "bids"),
        ),
    )


def assess(db: Any, day: float, plan: ev.Plan = SMALL, id_: int = 1) -> ev.State:
    row = db.execute("SELECT * FROM autonomy_epochs WHERE id = ?", (id_,)).fetchone()
    return ev.assess(db, row, plan, int(T0 + day * DAY))


def won(day: float, price: float = 0.5, shares: float = 10) -> dict[str, Any]:
    return {"buys": [(day, shares, price, 0.1)], "settle": (day + 1, 1)}


def three(db: Any) -> None:
    epoch(db)
    for e in ids(3, False):
        bet(db, e, **won(0.1))


def read(db: Any) -> Any:
    return cmd.handle_evidence(parse_args(["evidence", "--read"]), db)


def progress(db: Any) -> Any:
    return cmd.handle_evidence(parse_args(["evidence"]), db)


def values(r: dict[str, Any]) -> list[Any]:
    return [x["value"] for x in r["conditions"]]


class TestPlan:
    def test_the_approved_file_is_in_the_table(self) -> None:
        file = ROOT / "docs/roadmap/p3-evidence-plan.md"
        plan = ev.PLANS[hashlib.sha256(file.read_bytes()).hexdigest()]
        assert plan == ev.Plan(
            strategy="v4.0",
            events=600,
            min_days=90,
            max_days=365,
            settle_days=45,
            level=0.96,
            draws=10_000,
            seed=0,
            min_return=0.03,
            max_drawdown=0.2,
            holdout=5,
            max_epochs=2,
        )

    def test_the_holdout_rule(self) -> None:
        want = int(hashlib.sha256(b"77").hexdigest(), 16) % 5 == 0
        assert ev.in_holdout("77", SMALL) == want
        share = sum(ev.in_holdout(str(i), SMALL) for i in range(5000)) / 5000
        assert 0.18 < share < 0.22

    def test_an_epoch_under_another_plan_is_refused(self, db: Any) -> None:
        epoch(db, plan="d" * 64)
        for run in (progress, read):
            with pytest.raises(RuntimeError, match="dddddddddddd.*not in this pmbot"):
                run(db)

    def test_a_rehearsal_has_nothing_to_read(self, db: Any) -> None:
        assert "nothing to read" in progress(db).human
        epoch(db, plan=None)
        assert "nothing to read" in progress(db).human
        with pytest.raises(RuntimeError, match="nothing to read"):
            read(db)


class TestInterval:
    ROWS = [(f"e{i}", float(i % 7) - 2, 1.0 + i % 3) for i in range(60)]

    def test_the_default_is_what_it_was(self) -> None:
        def before(iterations: int) -> tuple[float, float]:
            from pmbot.eval.clusters import BOOTSTRAP_SEED

            rng = random.Random(BOOTSTRAP_SEED)
            rows = [(a, b) for _, a, b in sorted(self.ROWS)]
            got = []
            for _ in range(iterations):
                d = rng.choices(rows, k=len(rows))
                got.append(sum(x for x, _ in d) / sum(y for _, y in d))
            got.sort()
            n = len(got)
            return got[int(0.025 * n)], got[min(n - 1, int(0.975 * n))]

        for n in (200, 999, 1000):
            assert bootstrap_interval(self.ROWS, iterations=n) == before(n)

    def test_another_level_is_wider(self) -> None:
        a = bootstrap_interval(self.ROWS)
        b = bootstrap_interval(self.ROWS, level=0.99)
        assert a and b and b[0] < a[0] < a[1] < b[1]


class TestWhen:
    def test_the_first_day_with_no_open_event(self, db: Any) -> None:
        three(db)
        s = assess(db, 1)
        assert (s.status, s.events, s.open_events) == ("not due", 3, 3)
        # Two days are over on day 2 at 10:00, so the day ends at midnight after it.
        assert s.earliest == MIDNIGHT + 3 * DAY
        assert s.latest == MIDNIGHT + 4 * DAY
        assert assess(db, 2.5).status == "not due"
        s = assess(db, 2.6)  # 00:24 on day 3
        assert (s.status, s.cutoff) == ("due", MIDNIGHT + 3 * DAY)

    def test_an_open_event_holds_it_until_the_latest_date(self, db: Any) -> None:
        epoch(db)
        a, b, c_ = ids(3, False)
        bet(db, a, **won(0.1))
        bet(db, b, **won(0.1))
        bet(db, c_, [(0.2, 10, 0.5, 0.1)])
        assert assess(db, 3.5).status == "not due"
        s = assess(db, 3.6)
        assert (s.status, s.cutoff) == ("due", MIDNIGHT + 4 * DAY)

    @pytest.mark.parametrize(("second", "counts"), [(-1, True), (0, False)])
    @pytest.mark.parametrize("by", ["settlement", "sale"])
    def test_what_closes_at_the_45_day_limit(
        self, db: Any, second: int, counts: bool, by: str
    ) -> None:
        """Open at the limit: read at that moment, the open part a total loss."""
        epoch(db)
        a, b, c_ = ids(3, False)
        bet(db, a, **won(0.1))
        bet(db, b, **won(0.1))
        limit = MIDNIGHT + 4 * DAY
        day = (limit + second - T0) / DAY + 1e-9
        buy = [(0.1, 10, 0.5, 0.1)]
        part = (0.5, 4, 0.5, 0.1)  # sold early, counts in any case
        if by == "sale":
            bet(db, c_, buy, [part, (day, 6, 1.0, 0.0)])
        else:
            bet(db, c_, buy, [part], settle=(day, 1))
        s = assess(db, 9)
        assert (s.status, s.cutoff) == ("due", limit)
        r = ev.compute(db, s, SMALL)
        assert r["unresolved_events"] == (0 if counts else 1)
        open_part = 6.0 if counts else 0.0
        assert r["main"]["net_pnl"] == pytest.approx(9.8 + 2 - 5.2 + open_part)

    def test_only_events_of_the_sample_hold_it(self, db: Any) -> None:
        three(db)
        bet(db, "later", [(0.5, 10, 0.5, 0.1)])
        s = assess(db, 2.6)
        assert s.status == "due" and s.events == 3

    def test_a_later_position_on_a_sample_event_holds_it(self, db: Any) -> None:
        three(db)
        bet(db, ids(1, False)[0], [(2, 10, 0.5, 0.1)])
        assert assess(db, 2.6).status == "not due"

    def test_one_event_short_at_the_end_is_not_enough(self, db: Any) -> None:
        epoch(db)
        for e in ids(2, False):
            bet(db, e, **won(0.1))
        bet(db, "too-late", [(10.1, 10, 0.5, 0.1)])
        assert assess(db, 9.9).status == "not due"
        s = assess(db, 11)
        assert (s.status, s.verdict) == ("due", "not enough data")
        assert s.cutoff == T0 + 10 * DAY

    def test_599_events_in_365_days(self, db: Any) -> None:
        epoch(db)
        for i in range(599):
            bet(db, str(i), **won(i * 0.5))
        s = assess(db, 366, ev.P3)
        assert (s.status, s.verdict, s.events) == ("due", "not enough data", 599)

    def test_a_changed_setting_ends_it_void(self, db: Any) -> None:
        epoch(db, ended=T0 + 2 * DAY, reason="settings changed")
        for e in ids(3, False):
            bet(db, e, **won(0.1))
        s = assess(db, 5)
        assert s.status == "void" and "settings changed" in (s.reason or "")

    def test_an_end_after_the_cut_off_changes_nothing(self, db: Any) -> None:
        epoch(db, ended=T0 + 3 * DAY, reason="settings changed")
        for e in ids(3, False):
            bet(db, e, **won(0.1))
        assert assess(db, 5).status == "due"

    def test_the_drawdown_limit_is_final(self, db: Any) -> None:
        epoch(db, ended=T0 + 40 * DAY, reason="settings changed")
        bet(db, "1", **won(0.1))
        snapshot(db, 30, 0.2)
        s = assess(db, 41, ev.P3)
        assert (s.status, s.verdict) == ("due", "not passed")
        assert s.cutoff == T0 + 30 * DAY

    def test_only_paper_snapshots_of_the_epoch_count(self, db: Any) -> None:
        three(db)
        snapshot(db, -1, 0.5)
        snapshot(db, 1, 0.5, mode="live")
        snapshot(db, 1, 0.5, valuation=None)
        snapshot(db, 1, 0.199)
        snapshot(db, 3, 0.5)  # after the cut-off
        s = assess(db, 5)
        assert (s.status, s.verdict) == ("due", None)


class TestCalculation:
    def compute(self, db: Any, day: float = 5, plan: ev.Plan = SMALL) -> dict[str, Any]:
        s = assess(db, day, plan)
        assert s.status == "due" and ev.problem(db, s, plan) is None
        return ev.compute(db, s, plan)

    def test_a_ledger_worked_out_by_hand(self, db: Any) -> None:
        epoch(db)
        a, b, c_ = ids(3, False)
        # +10 − 4 − 0.10 = 5.90 on 4.10
        bet(db, a, [(0.1, 10, 0.4, 0.1)], settle=(1, 1))
        # Two positions on one event: 4×0.7 + 6×0.5 − 5 − 0.30 = 0.50 on 5.20
        # (a split), and −3.05 on 3.05 (NO, lost).
        bet(db, b, [(0.2, 10, 0.5, 0.2)], [(0.5, 4, 0.7, 0.1)], (1, 0.5))
        bet(db, b, [(0.3, 5, 0.6, 0.05)], settle=(1, 0), side="no")
        # Sold early: 2.8 − 4 − 0.20 = −1.40 on 4.10
        bet(db, c_, [(0.4, 10, 0.4, 0.1)], [(0.9, 10, 0.28, 0.1)])
        r = self.compute(db)
        assert r["main"]["net_pnl"] == pytest.approx(5.90 + 0.50 - 3.05 - 1.40)
        assert r["main"]["cost"] == pytest.approx(4.10 + 5.20 + 3.05 + 4.10)
        assert r["main"]["net_return"] == pytest.approx(1.95 / 16.45)
        assert (r["main"]["events"], r["main"]["positions"]) == (3, 4)
        assert r["interval"] is None  # three events have none
        assert r["verdict"] == "not passed"

    def test_the_interval_is_over_events(self, db: Any) -> None:
        plan = replace(SMALL, events=40)
        epoch(db)
        rows = []
        for i, e in enumerate(ids(40, False)):
            price = 0.3 + 0.01 * i
            for _ in range(1 + i % 2):
                bet(db, e, [(0.1, 10, price, 0.0)], settle=(1, float(i % 3 > 0)))
                rows.append((e, 10 * (i % 3 > 0) - 10 * price, 10 * price))
        r = self.compute(db, plan=plan)
        keyed = [(f"event:{e}", p, s) for e, p, s in rows]
        want = bootstrap_interval(keyed, iterations=200, seed=0, level=0.96)
        assert want and r["interval"] == pytest.approx(want)
        assert r["main"]["events"] == 40 and r["main"]["positions"] == 60

    def test_the_event_after_the_last_is_out(self, db: Any) -> None:
        three(db)
        base = self.compute(db)["main"]
        bet(db, "later", [(0.5, 1000, 0.5, 0)], settle=(1, 1))
        assert self.compute(db)["main"] == base

    def test_order_of_entry_decides_not_of_settlement(self, db: Any) -> None:
        epoch(db)
        a, b, c_, d = ids(4, False)
        bet(db, d, [(0.5, 100, 0.5, 0)], settle=(0.6, 1))
        for e in (a, b, c_):
            bet(db, e, **won(0.1))
        assert self.compute(db)["main"]["positions"] == 3
        assert self.compute(db)["main"]["net_pnl"] == pytest.approx(14.7)

    def test_unresolved_and_partly_sold(self, db: Any) -> None:
        epoch(db)
        a, b, c_ = ids(3, False)
        bet(db, a, **won(0.1))  # +4.90 on 5.10
        bet(db, b, [(0.1, 10, 0.5, 0.1)])  # −5.10 on 5.10
        bet(db, c_, [(0.1, 10, 0.5, 0.1)], [(0.5, 4, 0.8, 0.1)])  # −2.00 on 5.10
        r = self.compute(db)
        assert r["main"]["net_pnl"] == pytest.approx(4.9 - 5.1 - 2.0)
        assert r["unresolved_events"] == 2
        assert r["without_unresolved"]["net_return"] == pytest.approx(4.9 / 5.1)

    def test_an_unknown_fee_loses_the_whole_cost(self, db: Any) -> None:
        three(db)
        bet(db, ids(1, False)[0], [(0.2, 10, 0.5, None)], settle=(1, 1))
        r = self.compute(db)
        assert r["main"]["net_pnl"] == pytest.approx(3 * 4.9 - 5)
        assert r["counted_as_loss"] == {"fee_unknown": 1, "anomaly": 0}

    def test_a_fee_unknown_only_after_the_cut_off(self, db: Any) -> None:
        epoch(db)
        a, b, c_ = ids(3, False)
        bet(db, a, **won(0.1))
        bet(db, b, **won(0.1))
        bet(db, c_, [(0.1, 10, 0.5, 0.1)], [(6, 10, 0.9, None)])
        r = self.compute(db, 7)
        assert r["main"]["net_pnl"] == pytest.approx(9.8 - 5.1)

    def test_an_open_anomaly_loses_the_whole_cost(self, db: Any) -> None:
        three(db)
        db.execute("DELETE FROM settlements WHERE position_id = 1")
        r = self.compute(db)
        assert r["main"]["net_pnl"] == pytest.approx(9.8 - 5.1)
        assert r["counted_as_loss"] == {"fee_unknown": 0, "anomaly": 1}

    def test_a_result_that_changed_after_settlement(self, db: Any) -> None:
        three(db)
        conflict = {"booked": [1.0], "payout_yes": 0.0, "resolved": False}
        audit(db, "RESOLUTION_CONFLICT", "m2", conflict)
        r = self.compute(db)
        assert r["counted_as_loss"]["anomaly"] == 1
        audit(db, "RESOLUTION_CONFLICT", "not-ours", conflict)
        assert self.compute(db)["main"] == r["main"]

    def test_an_anomaly_of_no_position_stops_the_read(self, db: Any) -> None:
        three(db)
        db.execute(
            "INSERT INTO autonomy_decisions (created_at, kind, market_id, status) VALUES (1, 'entry', 'x', 'pending')"
        )
        why = ev.problem(db, assess(db, 5), SMALL)
        assert why and "decision #1 is pending" in why

    @pytest.mark.parametrize("column", ["realized_pnl", "fees"])
    def test_a_ledger_that_differs_stops_the_read(self, db: Any, column: str) -> None:
        three(db)
        db.execute(f"UPDATE positions SET {column} = {column} + 0.002 WHERE id = 2")
        why = ev.problem(db, assess(db, 5), SMALL)
        assert why and "position #2" in why
        assert "$" not in why  # it names the position, not what it earned

    def test_manual_positions_are_never_in_the_sample(self, db: Any) -> None:
        three(db)
        bet(db, "manual", [(0.0, 10, 0.5, 0)], settle=(1, 0), source="manual")
        r = self.compute(db)
        assert r["main"]["positions"] == 3

    def test_a_market_without_an_event_is_its_own(self, db: Any) -> None:
        epoch(db)
        for m in ids(3, False):
            bet(db, None, **won(0.1), market=m)
        assert self.compute(db)["main"]["events"] == 3

    def test_the_same_weeks_later_and_every_time(self, db: Any) -> None:
        epoch(db)
        a, b, c_ = ids(3, False)
        bet(db, a, **won(0.1))
        bet(db, b, **won(0.1))
        bet(db, c_, [(0.1, 10, 0.5, 0.1)], settle=(20, 1))  # settled long after
        first = self.compute(db, 4)
        bet(db, a, [(9, 50, 0.5, 0.1)], settle=(10, 1))
        snapshot(db, 12, 0.6)
        db.execute(
            "INSERT INTO audit_log (timestamp, type, payload) VALUES (?, 'RESEARCH_BUDGET_CHANGED', '{\"epoch_id\": 1}')",
            (T0 + 12 * DAY,),
        )
        assert self.compute(db, 34) == first == self.compute(db, 34)
        assert first["unresolved_events"] == 1

    def test_beside_the_result(self, db: Any) -> None:
        epoch(db)
        a, b, c_ = ids(3, False)
        bet(db, a, **won(0.1), model=0.8, price=0.5)
        bet(db, b, [(0.1, 10, 0.5, 0.1)], settle=(1, 0), side="no", category="Sports")
        bet(db, c_, [(0.1, 10, 0.5, 0.1)], settle=(1, 0.5))  # a split has no score
        for status, blocked in (("filled", 0), ("skipped", 0), ("skipped", 1)):
            db.execute(
                "INSERT INTO autonomy_decisions (created_at, kind, market_id, status, epoch_id, blocked) VALUES (?, 'entry', 'x', ?, 1, ?)",
                (T0 + 5, status, blocked),
            )
        db.execute(
            "INSERT INTO runs (started_at, status) VALUES (?, 'ok')", (T0 + DAY,)
        )
        r = self.compute(db)
        # YES at 0.8 and 0.6; both markets resolved YES.
        assert r["brier_model"] == pytest.approx((0.04 + 0.16) / 2)
        assert r["brier_market"] == pytest.approx(0.25)
        assert r["skill"] == pytest.approx(1 - 0.1 / 0.25)
        cats = {x["category"]: x for x in r["categories"]}
        assert cats["Sports"]["net_pnl"] == pytest.approx(-5.1)
        assert cats["Politics"]["net_pnl"] == pytest.approx(4.9 - 0.1)
        assert r["not_filled"] == {"skipped": 1, "blocked": 1}
        assert r["days_without_run"] == 2  # days 0, 1, 2: a run on day 1


class TestVerdict:
    """Each condition alone (plan §5). 40 main events and 10 of the holdout."""

    PLAN = replace(SMALL, events=50)

    def fill(self, db: Any, main: float, held: float, wobble: float = 0.0) -> None:
        """Sold a day later, so that the return of every event is chosen."""
        epoch(db)
        for i, e in enumerate(ids(40, False)):
            r = main + (wobble if i % 2 else -wobble)
            bet(db, e, [(0.1, 100, 0.5, 0)], [(1, 100, 0.5 * (1 + r), 0)])
        for e in ids(10, True):
            bet(db, e, [(0.1, 100, 0.5, 0)], [(1, 100, 0.5 * (1 + held), 0)])

    def result(self, db: Any) -> dict[str, Any]:
        s = assess(db, 5, self.PLAN)
        return ev.compute(db, s, self.PLAN)

    def oks(self, db: Any) -> list[Any]:
        return [x["ok"] for x in self.result(db)["conditions"]]

    def test_all_four(self, db: Any) -> None:
        self.fill(db, 0.10, 0.05)
        r = self.result(db)
        assert r["verdict"] == "passed"
        assert values(r) == pytest.approx([0.10, 0.10, 0.0, 0.05])
        assert r["holdout"]["events"] == 10

    def test_the_interval(self, db: Any) -> None:
        self.fill(db, 0.05, 0.05, wobble=0.9)
        assert self.oks(db) == [False, True, True, None]

    def test_the_minimum_return(self, db: Any) -> None:
        self.fill(db, 0.02, 0.05)
        assert self.oks(db) == [True, False, True, None]

    def test_the_drawdown(self, db: Any) -> None:
        self.fill(db, 0.10, 0.05)
        snapshot(db, 1.5, 0.25)
        r = self.result(db)
        assert [x["ok"] for x in r["conditions"]] == [None, None, False, None]
        assert r["verdict"] == "not passed" and "main" not in r

    def test_the_holdout(self, db: Any) -> None:
        self.fill(db, 0.10, 0.0)
        r = self.result(db)
        assert [x["ok"] for x in r["conditions"]] == [True, True, True, False]
        assert r["verdict"] == "not passed"

    def test_a_closed_holdout_is_never_calculated(
        self, db: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        def boom(*a: Any) -> Any:
            raise AssertionError("the holdout was opened")

        monkeypatch.setattr(ev, "open_holdout", boom)
        self.fill(db, 0.02, 0.0777)
        r = self.result(db)
        assert r["holdout"] is None and r["verdict"] == "not passed"
        text = "\n".join(
            cmd.render_result(
                {
                    **r,
                    "epoch_id": 1,
                    "read_at": T0,
                    "refusals": [],
                    "records_changed": False,
                }
            )
        )
        assert (
            "stays closed" in text and "7.8" not in text and "0.077" not in to_json(r)
        )
        assert sum(x["events"] for x in r["categories"]) == 40


STEPS = [
    "copying",
    "before recording the start",
    "after recording the start",
    "checking",
    "calculating",
    "before the file",
    "after the file",
    "after recording the result",
]


def killed_at(step: str, path: str) -> None:
    """Make the read in another process that dies at `step` as `kill -9` would:
    nothing after it runs, no cleanup either."""
    pid = os.fork()
    if pid:
        assert os.waitpid(pid, 0)[1] >> 8 == 9
        return

    def die(*a: Any, **k: Any) -> Any:
        os._exit(9)

    def at(name: str, real: Any, before: str, after: str, only: str = "") -> None:
        def run(*a: Any, **k: Any) -> Any:
            mine = not only or only in a
            if mine and step == before:
                die()
            out = real(*a, **k)
            if mine and step == after:
                die()
            return out

        setattr(cmd, name, run)

    if step == "copying":
        cmd.os.replace = die
    elif step == "checking":
        ev.problem = die
    elif step == "calculating":
        ev.compute = die
    elif "file" in step:
        at("write_atomic", cmd.write_atomic, "before the file", "after the file")
    else:
        word, kind = (
            ("result", "EVIDENCE_READ")
            if "result" in step
            else ("start", "EVIDENCE_READ_STARTED")
        )
        at(
            "audit",
            cmd.audit,
            f"before recording the {word}",
            f"after recording the {word}",
            kind,
        )
    try:
        read(create_db(path))
    finally:
        os._exit(1)


class TestCommand:
    def test_progress_shows_no_result(
        self, db: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        epoch(db)
        bet(db, ids(1, False)[0], [(0.1, 777, 0.4321, 0.1)], settle=(1, 1))
        snapshot(db, 1, 0.1234)
        clock(monkeypatch, T0 + 1.5 * DAY)
        out = progress(db)
        assert "1 of 3" in out.human and HASH[:12] in out.human
        both = (out.human + to_json(out.data)).lower()
        for word in ("p&l", "pnl", "return", "win", "holdout", "brier", "drawdown"):
            assert word not in both, word
        for number in ("440", "441", "335", "0.43", "0.12", "12.3"):
            assert number not in both, number
        # Nothing was written, and no copy made.
        assert not (Path(os.environ["PM_BOT_HOME"]) / "evidence").exists()
        assert db.execute("SELECT COUNT(*) FROM audit_log").fetchone()[0] == 0

    def test_the_possible_dates(self, db: Any, monkeypatch: pytest.MonkeyPatch) -> None:
        epoch(db)
        clock(monkeypatch, T0 + 0.1 * DAY)
        d = progress(db).data
        # 3 events at 2 a day take two days, but the minimum is longer.
        assert d.state.earliest == MIDNIGHT + 3 * DAY
        # The third as late as day 10, and three days for it to resolve.
        assert d.state.latest == MIDNIGHT + 14 * DAY

    def test_a_read_before_the_date_is_refused(
        self, db: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        three(db)
        clock(monkeypatch, T0 + DAY)
        with pytest.raises(RuntimeError, match="not due.*earliest"):
            read(db)
        assert db.execute("SELECT COUNT(*) FROM audit_log").fetchone()[0] == 0

    def test_one_read_and_only_one(
        self, db: Any, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        three(db)
        clock(monkeypatch, T0 + 5 * DAY)
        first = read(db)
        assert first.data["verdict"] == "not passed"
        assert "not passed" in first.human
        assert "nothing on" in first.human and "no edge" in first.human
        copy, file = (tmp_path / "evidence" / f"epoch-1.{x}" for x in ("db", "json"))
        started, done = db.execute(
            "SELECT type, payload FROM audit_log ORDER BY id"
        ).fetchall()
        assert (started[0], done[0]) == ("EVIDENCE_READ_STARTED", "EVIDENCE_READ")
        digest = hashlib.sha256(copy.read_bytes()).hexdigest()
        assert json.loads(started[1])["sha256"] == digest
        assert json.loads(file.read_text()) == json.loads(done[1]) == first.data
        assert file.stat().st_mode & 0o777 == copy.stat().st_mode & 0o777 == 0o600

        def boom(*a: Any) -> Any:
            raise AssertionError("calculated twice")

        monkeypatch.setattr(ev, "compute", boom)
        clock(monkeypatch, T0 + 50 * DAY)
        file.unlink()  # the audit log still has it
        assert read(db).data == first.data
        assert "read on" in progress(db).human

    @pytest.mark.parametrize("step", STEPS)
    def test_killed_at_any_step_it_uses_the_first_snapshot(
        self, db: Any, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, step: str
    ) -> None:
        three(db)
        clock(monkeypatch, T0 + 5 * DAY)
        killed_at(step, str(tmp_path / "polymarket-bot.db"))
        made = [p for p in tmp_path.glob("evidence/*.db")]
        assert bool(made) == (step != "copying")
        before = [p.read_bytes() for p in made]
        # Everything that could get in from the live database.
        db.execute("UPDATE fills SET price = 0.9 WHERE position_id = 1")
        db.execute("DELETE FROM settlements WHERE position_id = 2")
        db.execute(
            "UPDATE autonomy_epochs SET ended_at = ?, end_reason = 'x'", (T0 + DAY,)
        )
        snapshot(db, 1, 0.9)
        clock(monkeypatch, T0 + 9 * DAY)
        if step == "copying":  # there was no snapshot yet, and nothing was seen
            with pytest.raises(RuntimeError, match="void"):
                read(db)
            return
        r = read(db).data
        assert r["main"]["net_pnl"] == pytest.approx(14.7)
        assert (r["read_at"], r["cutoff"]) == (T0 + 5 * DAY, MIDNIGHT + 3 * DAY)
        assert r["epochs"][0]["ended_at"] is None
        assert [p.read_bytes() for p in tmp_path.glob("evidence/*.db")] == before
        n = "SELECT COUNT(*) FROM audit_log WHERE type = ?"
        for kind in ("EVIDENCE_READ_STARTED", "EVIDENCE_READ"):
            assert db.execute(n, (kind,)).fetchone()[0] == 1

    def test_a_changed_copy_is_refused(
        self, db: Any, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        three(db)
        clock(monkeypatch, T0 + 5 * DAY)
        monkeypatch.setattr(ev, "compute", lambda *a: 1 / 0)
        with pytest.raises(ZeroDivisionError):
            read(db)
        with open(tmp_path / "evidence" / "epoch-1.db", "ab") as f:
            f.write(b"x")
        with pytest.raises(RuntimeError, match="is not the copy"):
            read(db)

    def test_a_refused_read_can_be_made_after_the_repair(
        self, db: Any, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        three(db)
        clock(monkeypatch, T0 + 5 * DAY)
        off = "UPDATE positions SET realized_pnl = realized_pnl + ? WHERE id = 2"
        db.execute(off, (1,))
        with pytest.raises(RuntimeError, match="position #2"):
            read(db)
        kinds = [r[0] for r in db.execute("SELECT type FROM audit_log")]
        assert kinds == ["EVIDENCE_READ_STARTED", "EVIDENCE_READ_REFUSED"]
        assert "refused" in progress(db).human and "position #2" in progress(db).human
        first = (tmp_path / "evidence" / "epoch-1.db").read_bytes()
        db.execute(off, (-1,))
        bet(db, "new", [(5.5, 10, 0.5, 0.1)], settle=(6, 1))
        clock(monkeypatch, T0 + 8 * DAY)
        r = read(db).data
        assert r["cutoff"] == MIDNIGHT + 3 * DAY and r["main"]["events"] == 3
        (was,) = r["refusals"]
        assert "position #2" in was["reason"] and not r["records_changed"]
        # The refused snapshot stays, for anyone who asks what was repaired.
        assert (tmp_path / "evidence" / "epoch-1.db").read_bytes() == first
        assert (tmp_path / "evidence" / "epoch-1-2.db").exists()

    def test_a_repair_of_the_records_themselves_is_reported(
        self, db: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        three(db)
        clock(monkeypatch, T0 + 5 * DAY)
        db.execute("UPDATE fills SET fee = 0.2 WHERE position_id = 2")
        with pytest.raises(RuntimeError, match="position #2"):
            read(db)
        db.execute("UPDATE fills SET fee = 0.1 WHERE position_id = 2")
        out = read(db)
        assert out.data["records_changed"] is True
        assert "fills or settlements were changed" in out.human

    def test_a_repair_cannot_move_the_cut_off(
        self, db: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        three(db)
        clock(monkeypatch, T0 + 5 * DAY)
        db.execute("UPDATE positions SET realized_pnl = 99 WHERE id = 2")
        with pytest.raises(RuntimeError, match="position #2"):
            read(db)
        db.execute("UPDATE positions SET realized_pnl = 5 WHERE id = 2")
        late = MIDNIGHT + 3 * DAY + 60
        db.execute(
            "UPDATE settlements SET settled_at = ? WHERE position_id = 1", (late,)
        )
        with pytest.raises(RuntimeError, match="cut-off"):
            read(db)

    def test_a_closed_holdout_leaves_no_trace(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        """Two epochs that differ only in what the holdout earned give the same
        text, JSON, file and audit log, except for hashes of whole databases."""
        monkeypatch.setitem(ev.PLANS, HASH, replace(SMALL, events=50))
        seen = []
        for name, payout in (("a", 1.0), ("b", 0.0)):
            home = tmp_path / name
            home.mkdir()
            monkeypatch.setenv("PM_BOT_HOME", str(home))
            db = create_db(str(home / "polymarket-bot.db"))
            epoch(db)
            for e in ids(40, False):
                bet(db, e, [(0.1, 10, 0.5, 0.1)], settle=(1, 0))
            for e in ids(10, True):
                bet(db, e, [(0.1, 10, 0.5, 0.1)], settle=(1, payout))
            clock(monkeypatch, T0 + 5 * DAY)
            human, before = [], progress(db)
            human += [before.human, to_json(before.data)]
            r = read(db)
            assert r.data["holdout"] is None
            human += [r.human, to_json(r.data), progress(db).human]
            human.append((home / "evidence" / "epoch-1.json").read_text())
            human += [
                x[0]
                for x in db.execute(
                    "SELECT payload FROM audit_log WHERE type LIKE 'EVIDENCE%'"
                )
            ]
            text = "\n".join(human).replace(str(home), "HOME")
            seen.append(re.sub(r"[0-9a-f]{64}", "HASH", text))
        assert seen[0] == seen[1]

    def test_an_error_names_no_amount(
        self, db: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        epoch(db)
        for e in ids(2, False):
            bet(db, e, **won(0.1))
        pid = bet(db, ids(1, True)[0], [(0.1, 777, 0.4321, 0.1)], settle=(1, 1))
        db.execute("UPDATE positions SET realized_pnl = 123.45 WHERE id = ?", (pid,))
        clock(monkeypatch, T0 + 5 * DAY)
        with pytest.raises(RuntimeError) as err:
            read(db)
        said = str(err.value) + "".join(
            r[0] for r in db.execute("SELECT payload FROM audit_log")
        )
        assert "holdout" not in said
        for amount in ("123.45", "441", "335", "777"):
            assert amount not in re.sub(r"[0-9a-f]{64}", "", said)

    def test_it_waits_for_no_cycle(
        self, db: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        three(db)
        clock(monkeypatch, T0 + 5 * DAY)
        with runtime_lock(), pytest.raises(LockHeldError):
            read(db)

    def test_a_void_epoch_is_not_read(
        self, db: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        epoch(db, ended=T0 + DAY, reason="settings changed")
        clock(monkeypatch, T0 + 5 * DAY)
        assert "void" in progress(db).human
        with pytest.raises(RuntimeError, match="void.*settings changed"):
            read(db)

    def test_every_evidence_epoch_is_named(
        self, db: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        epoch(db, start=T0 - 9 * DAY, ended=T0 - DAY, reason="settings changed")
        epoch(db)
        for e in ids(3, False):
            bet(db, e, **won(0.1), epoch=2)
        clock(monkeypatch, T0 + 5 * DAY)
        r = read(db)
        assert [(x["id"], x["status"]) for x in r.data["epochs"]] == [
            (1, "void"),
            (2, "due"),
        ]
        assert "Epoch 1" in r.human and "void" in r.human

    def test_a_third_epoch_under_one_plan(
        self, db: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        for i in range(3):
            epoch(
                db, start=T0 - (2 - i) * DAY, ended=None if i == 2 else T0, reason="x"
            )
        clock(monkeypatch, T0 + DAY)
        assert "allows 2" in progress(db).human

    def test_an_older_epoch_still_to_be_read_comes_first(
        self, db: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        epoch(db, ended=T0 + 4 * DAY, reason="settings changed")
        for e in ids(3, False):
            bet(db, e, **won(0.1))
        epoch(db, start=T0 + 4 * DAY)
        clock(monkeypatch, T0 + 5 * DAY)
        assert read(db).data["epoch_id"] == 1
        assert progress(db).data.state.epoch_id == 2

    def test_the_real_ledger_agrees(
        self, db: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Booked by record_fill and settle_position, not by this file's helper."""
        from pmbot.trading import ledger
        from pmbot.trading.fees import FeeQuote

        epoch(db)
        monkeypatch.setattr(ledger, "current_epoch_id", lambda _db: 1)
        now, spent = [T0 + 100], 0.0
        start = paper_balance(db).cash
        monkeypatch.setattr(ledger, "now_sec", lambda: now[0])
        for i, e in enumerate(ids(3, False)):
            base = {
                "market_id": f"m{i}",
                "event_id": e,
                "asset_id": "a",
                "side": "yes",
                "order_type": "market",
                "requested_shares": 10,
                "bound": 0.5,
                "status": "submitting",
                "mode": "paper",
                "source": "runtime",
            }
            for action, shares, price in (("buy", 10, 0.4), ("sell", 4, 0.5)):
                order = {**base, "intent_id": f"{i}{action}", "action": action}
                cash = paper_balance(db).cash
                ref = ledger.create_order(db, {**order, "requested_shares": shares})
                ledger.record_fill(
                    db,
                    ref,
                    fill_id=f"{i}{action}",
                    shares=shares,
                    price=price,
                    price_source="book",
                    fee=FeeQuote(0.1, "estimated"),
                    timestamp=now[0],
                )
                ledger.update_order(db, ref, status="filled")
                if action == "buy":
                    spent += cash - paper_balance(db).cash
        now[0] = T0 + DAY
        for (pid,) in db.execute("SELECT id FROM positions").fetchall():
            ledger.settle_position(db, pid, 1)
        clock(monkeypatch, T0 + 5 * DAY)
        r = read(db).data
        # 2 + 6 − 4 − 0.2 on 4.1
        assert r["main"]["net_pnl"] == pytest.approx(3 * 3.8)
        assert r["main"]["cost"] == pytest.approx(3 * 4.1)
        # The account agrees: what it gained, and what the BUYs took out of it.
        # A fee counted twice, or left out of either, would show here.
        assert r["main"]["net_pnl"] == pytest.approx(paper_balance(db).cash - start)
        assert r["main"]["cost"] == pytest.approx(spent)


# --- made-up epochs through the read's own rules -------------------------------------

SIM = replace(ev.P3, draws=1000)


def simulated(args: tuple[int, float]) -> bool:
    """Whether 600 made-up events pass (as docs/roadmap/p3_sample_size.py bets)."""
    seed, edge = args
    rng = random.Random(f"evidence/{seed}/{edge}")
    rows = []
    for i in range(SIM.events):
        price = rng.uniform(0.15, 0.85)
        won = rng.random() < min(price + edge, 1.0)
        rows.append((f"{seed}-{i}", 15 / price * won - 15))
    main, held = (
        [ev.Row(e, pnl, 15.0) for e, pnl in rows if ev.in_holdout(e, SIM) == h]
        for h in (False, True)
    )
    return bool(ev.judge(main, lambda: held, 0.0, SIM)["verdict"] == "passed")


def test_no_edge_seldom_passes_and_a_large_one_mostly() -> None:
    jobs = [(i, e) for e in (0.0, 0.12) for i in range(300)]
    with ProcessPoolExecutor() as pool:
        got = list(pool.map(simulated, jobs, chunksize=10))
    assert sum(got[:300]) / 300 <= 0.03
    assert sum(got[300:]) / 300 > 0.8
