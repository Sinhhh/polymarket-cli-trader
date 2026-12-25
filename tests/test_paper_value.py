"""What the paper account is worth, and when it stops buying (roadmap v0.11.1 §7)."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

import pytest

from pmbot.db import create_db
from pmbot.db.repo import get_latest_snapshot, get_open_positions
from pmbot.polymarket.types import BookLevel, FeeParams, PmBalance, PmOrderBook
from pmbot.risk import circuit_breaker as cb
from pmbot.risk.circuit_breaker import check_circuit_breaker, take_snapshot
from pmbot.trading import valuation
from pmbot.trading.bankroll import get_bankroll, refresh_risk_snapshot
from pmbot.trading.ledger import create_order, record_fill
from pmbot.trading.orders import OrderRejectedError, execute_order
from pmbot.utils.bot_config import set_bot_setting
from test_paper_depth import req

T0 = 1_800_000_000
FEE = FeeParams(rate=0.07, exponent=1.0, taker_only=True)
Bids = list[tuple[float, float]]


class Market:
    """The books by asset id; an exception stands for a failed fetch."""

    def __init__(self) -> None:
        self.bids: dict[str, Bids | Exception] = {}
        self.calls = 0

    def __call__(self, asset: str) -> PmOrderBook:
        self.calls += 1
        b = self.bids.get(asset, [])
        if isinstance(b, Exception):
            raise b
        levels = [BookLevel(p, s) for p, s in b]
        return PmOrderBook(
            asset,
            levels,
            [],
            levels[0].price if levels else None,
            None,
            None,
            None,
            7.0,
        )


@pytest.fixture
def books(monkeypatch: pytest.MonkeyPatch) -> Market:
    m = Market()
    monkeypatch.setattr(valuation, "fetch_order_book", m)
    return m


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> Callable[[float], None]:
    at = [T0]
    monkeypatch.setattr(valuation, "now_sec", lambda: at[0])
    monkeypatch.setattr(cb, "now_sec", lambda: at[0])

    def go(hours: float) -> None:
        at[0] = int(T0 + hours * 3600)

    return go


def hold(
    db: Any, shares: float, price: float, *, asset: str = "yes-asset", fee: Any = FEE
) -> None:
    import json

    ref = create_order(
        db,
        {
            "market_id": asset,
            "asset_id": asset,
            "side": "yes",
            "action": "buy",
            "order_type": "limit",
            "requested_shares": shares,
            "bound": price,
            "mode": "paper",
            "source": "runtime",
            "status": "filled",
            "fee_schedule": json.dumps(fee.to_json()) if fee else None,
        },
    )
    from pmbot.trading.fees import fill_fee

    record_fill(
        db,
        ref,
        fill_id=f"f{ref}",
        shares=shares,
        price=price,
        price_source="paper_book",
        fee=fill_fee(fee, [(shares, price, "taker")]),
    )


def bal(value: float) -> PmBalance:
    return PmBalance(value, 0.0, 0.0, value, 0)


class TestWorkedExample:
    @pytest.mark.parametrize(
        "bids, value, equity, dd",
        [
            ([(0.50, 500)], 92.6400, 989.4454, 0.0106),
            ([(0.50, 100), (0.40, 500)], 83.5044, 980.3098, 0.0197),
            ([(0.50, 100)], 48.2500, 945.0554, 0.0549),
        ],
    )
    def test_the_three_books(
        self, books: Market, bids: Bids, value: float, equity: float, dd: float
    ) -> None:
        db = create_db(":memory:")
        get_bankroll(db, True)  # H = 1,000
        hold(db, 192, 0.52)
        books.bids["yes-asset"] = bids
        b = get_bankroll(db, True)
        assert b.balance is not None and b.problem is None
        assert b.available == pytest.approx(
            896.8054, abs=5e-5
        )  # sizing: cash, as before
        assert b.balance.positions_value == pytest.approx(value, abs=5e-5)
        assert b.balance.portfolio_value == pytest.approx(equity, abs=5e-5)
        s = get_latest_snapshot(db, "paper")
        assert s is not None
        assert s["drawdown_current"] == pytest.approx(dd, abs=5e-5)
        assert s["valuation"] == "bids" and s["fee_incomplete"] == 0

    def test_an_unknown_fee_schedule_is_flagged(self, books: Market) -> None:
        db = create_db(":memory:")
        hold(db, 100, 0.5, fee=None)
        books.bids["yes-asset"] = [(0.4, 1000)]
        b = get_bankroll(db, True)
        assert b.balance is not None and b.balance.positions_value == pytest.approx(40)
        s = get_latest_snapshot(db, "paper")
        assert s is not None and s["fee_incomplete"] == 1


class TestMarks:
    def test_a_failed_fetch_leaves_the_value_unknown(self, books: Market) -> None:
        db = create_db(":memory:")
        get_bankroll(db, True)
        before = get_latest_snapshot(db, "paper")
        hold(db, 100, 0.5)
        books.bids["yes-asset"] = ConnectionError("down")
        b = get_bankroll(db, True)
        assert b.problem is not None and "down" in b.problem
        assert get_latest_snapshot(db, "paper") == before  # no snapshot
        with pytest.raises(RuntimeError, match="value is unknown"):
            refresh_risk_snapshot(db, True)
        row = db.execute("SELECT * FROM position_marks").fetchone()
        assert row["value"] is None and "down" in row["error"]

    def test_one_unknown_mark_of_two_is_enough(self, books: Market) -> None:
        db = create_db(":memory:")
        hold(db, 100, 0.5)
        hold(db, 100, 0.5, asset="b")
        books.bids = {"yes-asset": [(0.5, 1000)], "b": TimeoutError("slow")}
        assert get_bankroll(db, True).problem is not None
        assert get_latest_snapshot(db, "paper") is None

    def test_no_bids_is_worth_nothing_and_is_valid(self, books: Market) -> None:
        db = create_db(":memory:")
        hold(db, 100, 0.5)
        books.bids["yes-asset"] = []
        b = get_bankroll(db, True)
        assert b.problem is None and b.balance is not None
        assert b.balance.positions_value == 0
        assert get_latest_snapshot(db, "paper") is not None

    def test_a_mark_is_reused_for_five_minutes(
        self, books: Market, clock: Callable[[float], None]
    ) -> None:
        db = create_db(":memory:")
        hold(db, 100, 0.5)
        books.bids["yes-asset"] = [(0.5, 1000)]
        get_bankroll(db, True)
        clock(299 / 3600)
        get_bankroll(db, True)
        assert books.calls == 1
        clock(301 / 3600)
        get_bankroll(db, True)
        assert books.calls == 2

    def test_a_changed_position_is_marked_again(self, books: Market) -> None:
        db = create_db(":memory:")
        hold(db, 100, 0.5)
        books.bids["yes-asset"] = [(0.5, 1000)]
        get_bankroll(db, True)
        hold(db, 50, 0.5)
        b = get_bankroll(db, True)
        assert books.calls == 2 and b.balance is not None
        assert b.balance.positions_value == pytest.approx(75 - 150 * 0.0175)

    def test_a_buy_is_refused_and_a_sell_is_not(
        self, books: Market, stub_book: Any
    ) -> None:
        stub_book([("0.48", "1000")], [("0.52", "1000")])
        db = create_db(":memory:")
        books.bids["yes-asset"] = [(0.48, 1000)]
        execute_order(db, req(shares=20))
        books.bids["yes-asset"] = ConnectionError("down")
        with pytest.raises(OrderRejectedError, match="value is unknown"):
            execute_order(db, req(shares=10))
        assert execute_order(db, req(shares=20, action="sell")).shares == 20
        assert get_open_positions(db, True) == []


class TestBreaker:
    def test_falling_bids_trip_it_and_a_recovery_clears_it(
        self, books: Market, clock: Callable[[float], None]
    ) -> None:
        set_bot_setting("risk.daily_loss_limit", 1e6)
        db = create_db(":memory:")
        get_bankroll(db, True)
        hold(db, 500, 0.5, fee=FeeParams(0.0, 1.0, True))
        for hours, bid, active in ((0, 0.45, False), (1, 0.09, True), (2, 0.4, False)):
            clock(hours)
            books.bids["yes-asset"] = [(bid, 1000)]
            get_bankroll(db, True)
            assert check_circuit_breaker(db, "paper").active is active, bid

    @pytest.mark.parametrize("gap", [30, 7 * 24])
    def test_a_loss_during_an_outage_is_not_forgotten(
        self, clock: Callable[[float], None], gap: int
    ) -> None:
        """Valid at $10,000, nothing for `gap` hours, then $9,700."""
        set_bot_setting("paper.bankroll", 10_000)
        db = create_db(":memory:")
        take_snapshot(db, bal(10_000), "paper")
        clock(gap)
        s = take_snapshot(db, bal(9_700), "paper")
        assert s["daily_pnl"] == pytest.approx(-300) and s["drawdown_current"] == 0.03
        assert check_circuit_breaker(db, "paper").active
        clock(gap + 23)
        assert take_snapshot(db, bal(9_700), "paper")["daily_pnl"] == -300
        assert check_circuit_breaker(db, "paper").active
        clock(gap + 24)
        assert take_snapshot(db, bal(9_700), "paper")["daily_pnl"] == 0
        assert not check_circuit_breaker(db, "paper").active

    def test_a_young_account_is_measured_from_its_first_snapshot(
        self, clock: Callable[[float], None]
    ) -> None:
        db = create_db(":memory:")
        assert take_snapshot(db, bal(1000), "paper")["daily_pnl"] == 0
        clock(5)
        take_snapshot(db, bal(990), "paper")
        clock(10)
        assert take_snapshot(db, bal(950), "paper")["daily_pnl"] == -50

    def test_snapshots_that_cannot_be_read_are_not_a_new_account(
        self, clock: Callable[[float], None]
    ) -> None:
        db = create_db(":memory:")
        take_snapshot(db, bal(1000), "paper")
        db.execute("UPDATE risk_snapshots SET portfolio_value = NULL")
        with pytest.raises(RuntimeError, match="cannot be read"):
            refresh_risk_snapshot(db, True)

    def test_values_at_cost_from_before_are_not_compared(self) -> None:
        db = create_db(":memory:")
        db.execute(
            "INSERT INTO risk_snapshots (timestamp, portfolio_value, drawdown_current, daily_pnl, mode)"
            " VALUES (1, 5000, 0.9, -900, 'paper')"
        )
        assert get_latest_snapshot(db, "paper") is None
        s = take_snapshot(db, bal(1000), "paper")
        assert s["drawdown_current"] == 0 and s["daily_pnl"] == 0

    def test_the_live_account_keeps_its_rule(
        self, clock: Callable[[float], None]
    ) -> None:
        db = create_db(":memory:")
        take_snapshot(db, bal(1000), "live")
        clock(30)
        assert take_snapshot(db, bal(900), "live")["daily_pnl"] == 0


def test_status_shows_the_account_and_an_old_baseline(
    clock: Callable[[float], None],
) -> None:
    from pmbot.autonomy.status import autonomy_status, render_autonomy

    set_bot_setting("autonomy.paper", True)
    db = create_db(":memory:")
    take_snapshot(db, bal(1000), "paper")
    clock(1)
    take_snapshot(db, bal(990), "paper")
    text = "\n".join(render_autonomy(autonomy_status(db)))  # type: ignore[arg-type]
    assert "equity $990.00" in text and "baseline" not in text
    clock(72)
    take_snapshot(db, bal(980), "paper")
    text = "\n".join(render_autonomy(autonomy_status(db)))  # type: ignore[arg-type]
    assert "baseline is 71 h old" in text


def test_the_portfolio_shows_the_same_value(books: Market) -> None:
    from pmbot.cli.parse_args import parse_args
    from pmbot.commands.portfolio import handle_portfolio

    db = create_db(":memory:")
    hold(db, 192, 0.52)
    books.bids["yes-asset"] = [(0.50, 500)]
    data = handle_portfolio(parse_args(["portfolio", "--paper"]), db, True).data
    assert data["equity"] == pytest.approx(989.4454, abs=5e-5)
    db.execute("DELETE FROM position_marks")
    books.bids["yes-asset"] = ConnectionError("down")
    res = handle_portfolio(parse_args(["portfolio", "--paper"]), db, True)
    assert res.data["equity"] is None and "unknown" in res.human
