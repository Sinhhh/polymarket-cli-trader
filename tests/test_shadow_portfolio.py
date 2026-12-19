"""Shadow portfolio: hypothetical positions from every gate-passing decision."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from conftest import make_market
from pmbot.cli.parse_args import parse_args
from pmbot.commands import review as review_mod
from pmbot.commands.review import handle_review
from pmbot.db import create_db
from pmbot.history import store
from pmbot.history.shadow import shadow_positions, summarize
from pmbot.polymarket.public import MarketFetch
from pmbot.utils.bot_config import set_bot_setting
from test_history import Prov, analyze, output
from test_review import book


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


@pytest.fixture
def no_orders(monkeypatch: pytest.MonkeyPatch) -> list[Any]:
    import pmbot.trading.orders as orders

    calls: list[Any] = []

    def boom(*a: Any, **k: Any) -> Any:
        calls.append(a)
        raise AssertionError("the shadow portfolio must never place an order")

    monkeypatch.setattr(orders, "execute_order", boom)
    return calls


def opened(db: Any) -> list[dict[str, Any]]:
    return [
        e["payload"] | {"_id": e["id"]} for e in store.events(db, store.SHADOW_OPEN)
    ]


class TestOpening:
    def test_passing_decision_opens_one_linked_position(
        self, home: Path, prov: Prov, no_orders: list[Any]
    ) -> None:
        db = create_db(":memory:")
        d = analyze(db)
        assert d.risk_gate is not None and d.risk_gate.passed and d.kelly is not None
        [s] = opened(db)
        decision = store.events(db, store.DECISION)[0]
        assert (
            d.shadow_position_id == s["_id"]
            and s["decision_event_id"] == decision["id"]
        )
        assert s["side"] == d.kelly.side and s["shares"] == d.kelly.shares
        assert s["entry_vwap"] == d.kelly.entry_price and s["cost"] == d.kelly.dollars
        assert s["report_id"] == d.report.id and s["asset_id"] == "yes-asset"
        assert s["timing"] == "OPEN_WINDOW" and "full-Kelly" in s["sizing_policy"]
        assert db.execute("SELECT COUNT(*) FROM trades").fetchone()[0] == 0
        assert db.execute("SELECT COUNT(*) FROM positions").fetchone()[0] == 0
        assert no_orders == []

    def test_one_open_position_per_market(self, home: Path, prov: Prov) -> None:
        db = create_db(":memory:")
        analyze(db)
        second = analyze(db, refresh=True)
        assert second.shadow_position_id is None and len(opened(db)) == 1
        analyze(db, market=make_market(id="502", slug="other"))
        assert len(opened(db)) == 2

    @pytest.mark.parametrize(
        "setup",
        [
            lambda: set_bot_setting("shadow.enabled", False),
            lambda: set_bot_setting("history.enabled", False),
        ],
    )
    def test_disabled(self, home: Path, prov: Prov, setup: Any) -> None:
        setup()
        db = create_db(":memory:")
        analyze(db)
        assert opened(db) == []

    def test_failed_gates_open_nothing(self, home: Path, prov: Prov) -> None:
        db = create_db(":memory:")
        # Market at 99%: the sanity gate fails.
        d = analyze(
            db, market=make_market(best_bid=0.98, best_ask=0.99, last_trade_price=0.99)
        )
        assert d.risk_gate is not None and not d.risk_gate.passed
        assert opened(db) == []

    def test_no_clob_size_opens_nothing(self, home: Path, prov: Prov) -> None:
        def broken(asset: str) -> Any:
            raise TimeoutError("down")

        db = create_db(":memory:")
        analyze(db, book_fetcher=broken)
        assert opened(db) == []

    def test_grade_d_opens_nothing(
        self, home: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        import pmbot.research as research

        p = Prov(output(evidence_grade="D"))
        monkeypatch.setattr(research, "create_research_provider", lambda model=None: p)
        db = create_db(":memory:")
        analyze(db)
        assert opened(db) == []


def resolve(db: Any, market_id: str, yes: bool) -> None:
    store.record_event(
        db,
        store.RESOLUTION,
        market_id,
        {"yes_won": yes, "outcome": "YES" if yes else "NO"},
    )


class TestPositions:
    def test_resolution_closes_with_hold_to_resolution_pnl(
        self, home: Path, prov: Prov
    ) -> None:
        db = create_db(":memory:")
        a = analyze(db).kelly
        b = analyze(db, market=make_market(id="502", slug="other")).kelly
        assert a is not None and b is not None and a.side == "yes"
        resolve(db, "501", True)
        resolve(db, "502", False)
        pos = {p.market_id: p for p in shadow_positions(db)}
        assert not pos["501"].open and pos["501"].pnl == pytest.approx(a.shares * (1 - a.entry_price))  # type: ignore[operator]
        assert pos["502"].pnl == pytest.approx(-b.shares * b.entry_price)  # type: ignore[operator]
        s = summarize(list(pos.values()))
        assert (s.open, s.resolved, s.wins) == (0, 2, 1)
        assert s.hold_pnl == pytest.approx(pos["501"].pnl + pos["502"].pnl)  # type: ignore[operator]
        assert "won" in s.line() and "gross of fees" in s.line()

    def test_malformed_event_is_skipped(self, home: Path) -> None:
        db = create_db(":memory:")
        store.record_event(db, store.SHADOW_OPEN, "9", {"side": "yes"})
        assert shadow_positions(db) == []


@pytest.fixture
def market_feed(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    state: dict[str, Any] = {"bid": 0.6}
    markets = {m.id: m for m in (make_market(), make_market(id="502", slug="other"))}
    monkeypatch.setattr(
        review_mod,
        "fetch_markets_by_ids",
        lambda ids, *, closed: MarketFetch(
            {i: markets[i] for i in ids if i in markets}, []
        ),
    )
    monkeypatch.setattr(
        review_mod, "fetch_order_book", lambda a: book([(state["bid"], 1000)], a)
    )
    return state


def run(db: Any, *argv: str) -> Any:
    return handle_review(parse_args(["review", *argv]), db, True)


class TestShadowReview:
    def test_reviews_shadow_positions_and_never_suggests_a_sell(
        self, home: Path, prov: Prov, market_feed: dict[str, Any], no_orders: list[Any]
    ) -> None:
        db = create_db(":memory:")
        analyze(db)
        market_feed["bid"] = 0.9  # selling now beats the model's 60%: EXIT
        res = run(db, "--shadow")
        [row] = res.data.rows
        assert res.data.mode == "shadow" and row.action == "EXIT"
        assert row.suggested_command is None and row.position_id == opened(db)[0]["_id"]
        assert any("Shadow portfolio: 1 open" in n for n in res.data.notes)
        assert any("hypothetical" in x for x in res.data.limitations)
        assert "pmbot sell" not in res.human
        # The paper ledger is untouched and still empty.
        assert run(db).data.rows == []

    def test_record_links_shadow_observations_apart_from_the_ledger(
        self, home: Path, prov: Prov, market_feed: dict[str, Any]
    ) -> None:
        set_bot_setting("history.book_levels", 5)
        db = create_db(":memory:")
        analyze(db)
        run(db, "--shadow", "--record")
        run(db, "--shadow", "--record")
        obs = [
            e["payload"] | {"_id": e["id"]}
            for e in store.events(db, store.REVIEW_OBSERVATION)
        ]
        assert [o["mode"] for o in obs] == ["shadow", "shadow"]
        assert (
            obs[1]["prev_event_id"] == obs[0]["_id"]
            and obs[1]["unchanged_since_prev"] is True
        )
        assert obs[0]["asset_id"] == "yes-asset" and obs[0]["snapshot_id"] is not None
        assert obs[0]["position_id"] == opened(db)[0]["_id"]

    def test_resolved_positions_leave_the_review(
        self, home: Path, prov: Prov, market_feed: dict[str, Any]
    ) -> None:
        db = create_db(":memory:")
        analyze(db)
        resolve(db, "501", True)
        res = run(db, "--shadow")
        assert res.data.rows == [] and "No open shadow positions." in res.human
        assert "1 resolved" in res.human


def test_parser_accepts_shadow() -> None:
    a = parse_args(["review", "--shadow", "--record", "--json"])
    assert a.shadow and a.record and a.json
    assert not parse_args(["review"]).shadow
