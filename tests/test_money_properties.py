"""Statements about money that hold for every input, not for a few examples
(docs/roadmap/software-factory.md, stage 3). Hypothesis looks for a counterexample
and shrinks it to the smallest one.

Expected values come from arithmetic written here, never from the module under test.
tests/test_money_bugs.py plants bugs to show that these properties can fail."""

from __future__ import annotations

import math
from fractions import Fraction
from typing import Any

from hypothesis import assume, given, settings
from hypothesis import strategies as st

from pmbot.db import create_db
from pmbot.db.repo import find_open_position
from pmbot.polymarket.types import BookLevel, FeeParams
from pmbot.risk.kelly import kelly_on_books
from pmbot.trading.bankroll import paper_balance
from pmbot.trading.execution import (
    ExecutionEstimate,
    kelly_walk,
    max_shares_within_notional,
    walk_buy,
    walk_sell,
)
from pmbot.trading.fees import FeeQuote, fee_total, fill_fee, match_fee
from pmbot.trading.ledger import create_order, record_fill, settle_position

money = settings(max_examples=300, deadline=None)

# Prices on the finest tick (0.001), sizes in hundredths of a share.
prices = st.integers(1, 999).map(lambda n: n / 1000)
shares_ = st.integers(1, 1_000_000).map(lambda n: n / 100)
books = st.lists(
    st.builds(BookLevel, prices, shares_), max_size=8, unique_by=lambda lv: lv.price
)
fees = st.builds(
    FeeParams,
    rate=st.integers(0, 250).map(lambda n: n / 1000),
    exponent=st.sampled_from([1.0, 2.0]),
    taker_only=st.booleans(),
)
probs = st.integers(1, 99).map(lambda n: n / 100)


# Fees -----------------------------------------------------------------------------


def exact_fee(f: FeeParams, shares: float, price: float) -> Fraction:
    p = Fraction(str(price))
    return (
        Fraction(str(shares)) * Fraction(str(f.rate)) * (p * (1 - p)) ** int(f.exponent)
    )


@money
@given(f=fees, shares=shares_, price=prices)
def test_a_match_fee_is_the_formula_to_a_thousandth_of_a_cent(
    f: FeeParams, shares: float, price: float
) -> None:
    fee = match_fee(f, shares=shares, price=price)
    assert fee >= 0
    assert abs(Fraction(fee) - exact_fee(f, shares, price)) <= Fraction(51, 10**7)
    maker = match_fee(f, shares=shares, price=price, role="maker")
    assert maker == (0 if f.taker_only else fee)


@money
@given(f=st.none() | fees, legs=st.lists(st.tuples(shares_, prices), max_size=6))
def test_a_fill_costs_the_sum_of_its_matches_and_an_unknown_fee_is_never_zero(
    f: FeeParams | None, legs: list[tuple[float, float]]
) -> None:
    q = fill_fee(f, [(s, p, "taker") for s, p in legs])
    if f is None:
        assert (q.fee, q.source) == (None, "unknown")
        return
    assert q.fee is not None and q.source == "estimated"
    want = sum((exact_fee(f, s, p) for s, p in legs), Fraction(0))
    assert abs(Fraction(q.fee) - want) <= Fraction(51, 10**7) * (len(legs) + 1)


@money
@given(
    known=st.lists(
        st.none() | st.integers(0, 10**7).map(lambda n: n / 10**5), max_size=6
    )
)
def test_one_unknown_fee_makes_the_total_unknown(known: list[float | None]) -> None:
    total, source = fee_total(
        [
            {"fee": f, "fee_source": "unknown" if f is None else "estimated"}
            for f in known
        ]
    )
    if not known:
        assert (total, source) == (None, "none")
    elif None in known:
        assert source == "unknown"
    else:
        assert source == "estimated"
    paid = [f for f in known if f is not None]
    assert total == (None if not paid else round(sum(paid), 5))


# Walking the book -----------------------------------------------------------------


def check_walk(
    est: ExecutionEstimate, reachable: list[BookLevel], shares: float
) -> None:
    """`reachable`: the levels within the bound, best first."""
    depth = sum(lv.size for lv in reachable)
    assert math.isclose(est.fillable_shares, min(shares, depth), abs_tol=1e-5)
    assert math.isclose(est.fillable_shares + est.unfilled_shares, shares, abs_tol=1e-5)
    # The best levels first, each used up before the next is touched.
    assert [p for _, p in est.matches] == [
        lv.price for lv in reachable[: len(est.matches)]
    ]
    for (taken, _), lv in zip(est.matches[:-1], reachable, strict=False):
        assert taken == lv.size
    cost = sum(s * p for s, p in est.matches)
    assert math.isclose(est.gross_cost, cost, abs_tol=1e-5)
    if est.matches:
        assert est.marginal_price == est.matches[-1][1]
        assert est.gross_vwap is not None and math.isclose(
            est.gross_vwap * est.fillable_shares, cost, rel_tol=1e-3, abs_tol=1e-5
        )
    else:
        assert est.gross_vwap is None and est.marginal_price is None


@money
@given(book=books, shares=shares_, bound=prices)
def test_a_buy_takes_the_cheapest_shares_within_its_limit(
    book: list[BookLevel], shares: float, bound: float
) -> None:
    reachable = sorted(
        (lv for lv in book if lv.price <= bound), key=lambda lv: lv.price
    )
    check_walk(walk_buy(book, shares, max_price=bound), reachable, shares)


@money
@given(book=books, shares=shares_, bound=prices)
def test_a_sell_takes_the_dearest_bids_within_its_limit(
    book: list[BookLevel], shares: float, bound: float
) -> None:
    reachable = sorted(
        (lv for lv in book if lv.price >= bound), key=lambda lv: -lv.price
    )
    check_walk(walk_sell(book, shares, min_price=bound), reachable, shares)


@money
@given(book=books, shares=shares_, cash=st.integers(0, 10**6).map(lambda n: n / 100))
def test_a_buy_never_spends_more_than_its_budget(
    book: list[BookLevel], shares: float, cash: float
) -> None:
    est = walk_buy(book, shares, max_cost=cash)
    assert est.gross_cost <= cash + 1e-5
    # Short of the shares asked for, either the budget or the book is used up.
    if est.unfilled_shares > 1e-5:
        depth = sum(lv.size for lv in book)
        assert math.isclose(est.gross_cost, cash, abs_tol=1e-5) or math.isclose(
            est.fillable_shares, depth, abs_tol=1e-5
        )


@money
@given(book=books, shares=shares_, cap=st.integers(1, 50_000).map(lambda n: n / 100))
def test_an_order_within_the_notional_cap_is_the_largest_one(
    book: list[BookLevel], shares: float, cap: float
) -> None:
    def notional(n: float) -> float:
        limit = walk_buy(book, n).marginal_price
        return n * limit if limit is not None else 0.0

    depth = sum(lv.size for lv in book)
    n = max_shares_within_notional(book, shares, cap)
    assert 0 <= n <= min(shares, depth) + 1e-6
    assert notional(n) <= cap + 1e-4
    more = n + 0.01
    if more <= min(shares, depth):
        assert notional(more) > cap


# Kelly ----------------------------------------------------------------------------


def growth(q: float, book: list[BookLevel], bankroll: float, n: float) -> float:
    """Expected log wealth after buying n shares that pay $1 with probability q."""
    left, cost = n, 0.0
    for lv in sorted(book, key=lambda lv: lv.price):
        take = min(left, lv.size)
        cost += take * lv.price
        left -= take
    if bankroll - cost <= 0:
        return -math.inf
    return q * math.log(bankroll - cost + n) + (1 - q) * math.log(bankroll - cost)


@money
@given(q=probs, book=books, bankroll=st.integers(1, 100_000))
def test_no_other_size_grows_wealth_faster_than_full_kelly(
    q: float, book: list[BookLevel], bankroll: int
) -> None:
    n, _ = kelly_walk(q, book, float(bankroll))
    depth = sum(lv.size for lv in book)
    assert 0 <= n <= depth + 1e-6
    best = growth(q, book, bankroll, n)
    for other in (0.0, n * 0.5, n * 0.99, n * 1.01, n * 1.5, n + 1, depth):
        if other <= depth:
            assert growth(q, book, bankroll, other) <= best + 1e-9


@money
@given(
    q=probs,
    yes=books,
    no=books,
    fee=st.none() | fees,
    bankroll=st.integers(0, 100_000),
    multiplier=st.sampled_from([0.25, 0.5, 1.0]),
    haircut=st.sampled_from([0.5, 1.0]),
    position=st.integers(1, 100).map(lambda n: n / 100),
    min_edge=st.integers(0, 20).map(lambda n: n / 100),
    max_shares=st.integers(1, 1000),
    max_notional=st.integers(1, 1000),
)
def test_a_kelly_size_respects_every_limit(
    q: float, yes: list[BookLevel], no: list[BookLevel], fee: FeeParams | None, bankroll: int, multiplier: float, haircut: float, position: float,
    min_edge: float, max_shares: int, max_notional: int,
) -> None:  # fmt: skip
    k = kelly_on_books(
        model_prob=q, yes_asks=yes, no_asks=no, bankroll=bankroll, multiplier=multiplier, max_position_pct=position, min_edge=min_edge,
        fee=fee, liquidity_haircut=haircut, max_order_shares=max_shares, max_order_notional=max_notional,
    )  # fmt: skip
    assert (k.shares > 0) == (k.skipped_reason is None)
    if fee is None or bankroll == 0:
        assert k.shares == 0
    if k.shares == 0:
        assert k.dollars == 0
        return
    assert (
        fee is not None
        and k.limit_price is not None
        and k.full_kelly_shares is not None
    )
    book, win = (yes, q) if k.side == "yes" else (no, 1 - q)
    fill = walk_buy(book, k.shares, max_price=k.limit_price)
    assert math.isclose(
        fill.fillable_shares, k.shares, abs_tol=1e-5
    ), "the limit fills every share"
    paid = sum(
        Fraction(str(p)) * Fraction(s) + exact_fee(fee, s, p) for s, p in fill.matches
    )
    cent = 0.0051  # dollars are rounded to the cent, fees to a thousandth of one
    assert abs(k.dollars - float(paid)) <= cent
    assert paid <= position * bankroll + 1e-3
    assert (
        k.shares <= min(max_shares, k.full_kelly_shares * multiplier * haircut) + 1e-5
    )
    assert k.shares * k.limit_price <= max_notional + 1e-4
    # Every share is worth buying: the dearest one still has the edge asked for.
    last = k.limit_price + float(exact_fee(fee, 1, k.limit_price))
    assert win - last >= min_edge - 1e-6


@money
@given(
    q=st.integers(400, 950).map(lambda n: n / 1000),
    min_edge=st.integers(10, 200).map(lambda n: n / 1000),
    band=st.integers(0, 60).map(lambda n: n / 1000),
    fee=fees,
)
def test_a_dearer_level_is_bought_only_for_its_own_edge(
    q: float, min_edge: float, band: float, fee: FeeParams
) -> None:
    """The second level is worth its price before fees, by `band`. Independent random
    books almost never land where only the fee decides, so this one aims there."""
    second = round(q - min_edge - band, 3)
    first = round(second - 0.1, 3)
    k = kelly_on_books(
        model_prob=q, yes_asks=[BookLevel(first, 10), BookLevel(second, 1e6)], no_asks=[], bankroll=100_000, multiplier=1, max_position_pct=1,
        min_edge=min_edge, fee=fee,
    )  # fmt: skip
    margin = band - float(exact_fee(fee, 1, second))
    assume(abs(margin) > 1e-6)
    assert (k.shares > 10) == (margin > 0)


@money
@given(
    part=st.integers(1, 1000).map(lambda n: n / 1000),
    ask=prices,
    fee=fees,
    bankroll=st.integers(1, 100_000),
)
def test_nothing_is_bought_without_an_edge(
    part: float, ask: float, fee: FeeParams, bankroll: int
) -> None:
    q = ask * part  # never above the ask
    k = kelly_on_books(
        model_prob=q, yes_asks=[BookLevel(ask, 1e6)], no_asks=[], bankroll=bankroll, multiplier=1, max_position_pct=1, min_edge=0, fee=fee
    )  # fmt: skip
    assert k.shares == 0


# The ledger -----------------------------------------------------------------------

steps = st.lists(
    st.tuples(
        st.sampled_from(["buy", "buy", "sell", "settle"]),
        st.sampled_from(["yes", "no"]),
        st.integers(
            1, 20_000
        ),  # hundredths of a share to buy; the part of 20,000 to sell
        prices,
        st.none() | st.integers(0, 100_000).map(lambda n: n / 10**5),
        st.booleans(),  # book the same fill a second time
    ),
    max_size=12,
)


def book_fill(
    db: Any,
    n: int,
    action: str,
    side: str,
    shares: float,
    price: float,
    fee: float | None,
    twice: bool,
) -> None:
    ref = create_order(
        db,
        {
            "market_id": "m1", "asset_id": f"{side}-asset", "side": side, "action": action, "order_type": "market", "requested_shares": shares,
            "bound": price, "mode": "paper", "source": "cli",
        },
    )  # fmt: skip
    quote = FeeQuote(fee, "unknown" if fee is None else "estimated")
    first = record_fill(
        db,
        ref,
        fill_id=f"f{n}",
        shares=shares,
        price=price,
        price_source="paper_book",
        fee=quote,
    )
    assert first is not None
    if twice:
        assert (
            record_fill(
                db,
                ref,
                fill_id=f"f{n}",
                shares=shares,
                price=price,
                price_source="paper_book",
                fee=quote,
            )
            is None
        )


@settings(max_examples=100, deadline=None)
@given(history=steps)
def test_cash_and_positions_are_what_the_trades_add_up_to(
    history: list[tuple[str, str, int, float, float | None, bool]],
) -> None:
    db = create_db(":memory:")
    try:
        cash = Fraction(1000)  # paper.bankroll
        held = {"yes": Fraction(0), "no": Fraction(0)}
        for n, (what, side, amount, price, fee, twice) in enumerate(history):
            p = Fraction(str(price))
            if what == "buy":
                size = Fraction(amount, 100)
                book_fill(db, n, "buy", side, float(size), price, fee, twice)
                cash -= size * p + Fraction(str(fee or 0))
                held[side] += size
            elif what == "sell":
                # Whole hundredths, as orders are, and never more than is held.
                size = Fraction(int(held[side] * 100 * amount / 20_000), 100)
                if size == 0:
                    continue
                book_fill(db, n, "sell", side, float(size), price, fee, twice)
                cash += size * p - Fraction(str(fee or 0))
                held[side] -= size
            elif held[side]:
                payout = [0.0, 0.5, 1.0][amount % 3]
                pos = find_open_position(db, "m1", side, True)
                assert pos is not None
                settle_position(db, pos["id"], payout)
                cash += held[side] * Fraction(payout)
                held[side] = Fraction(0)
            assert math.isclose(paper_balance(db).cash, cash, abs_tol=1e-4)
            for s, want in held.items():
                pos = find_open_position(db, "m1", s, True)
                assert math.isclose(pos["shares"] if pos else 0.0, want, abs_tol=1e-6)
    finally:
        db.close()
