"""A live market BUY spends dollars (the SDK has no share-sized market BUY), so
it must spend what the requested shares cost on the book, not shares × bound:
at a better price that budget buys more shares than were sized and checked."""

from __future__ import annotations

from types import SimpleNamespace as NS
from typing import Any

import pytest

from pmbot.db import create_db
from pmbot.trading import orders
from pmbot.trading.orders import execute_order
from test_paper_depth import ASKS, BIDS, req


class Sent(list[dict[str, Any]]):
    """What was posted, and the response the next post returns."""

    resp: dict[str, Any]


@pytest.fixture
def sent(stub_book: Any, monkeypatch: pytest.MonkeyPatch, live_account: Any) -> Sent:
    stub_book(BIDS, ASKS)
    out = Sent()
    out.resp = {"making_amount": None, "taking_amount": None}

    def place(**kw: Any) -> Any:
        out.append(kw)
        return NS(order_id="m1", status="matched", error=None, raw=None, **out.resp)

    monkeypatch.setattr(orders, "place_market_order", place)
    return out


def audits(db: Any, kind: str) -> list[Any]:
    return db.execute(
        "SELECT payload FROM audit_log WHERE type = ?", (kind,)
    ).fetchall()


class TestMarketBuyAmount:
    @pytest.mark.parametrize(
        ("shares", "amount"),
        [
            (10, 4.40),  # all at the touch: 10 × 0.44
            (25, 11.15),  # 10 × 0.44 + 15 × 0.45, not 25 × 0.46 = 11.50
            (100, 13.40),  # the bound (0.46) leaves 30 shares: 10 × 0.44 + 20 × 0.45
        ],
    )
    def test_spends_the_book_cost_of_the_requested_shares(
        self, sent: Sent, shares: float, amount: float
    ) -> None:
        execute_order(create_db(":memory:"), req(paper=False, shares=shares))
        assert sent[0]["amount"] == pytest.approx(amount)
        assert sent[0]["price_limit"] == 0.46

    def test_rounds_the_budget_up_to_the_cent(self, sent: Sent) -> None:
        # 12.3 shares = 4.40 + 2.3 × 0.45 = 5.435: rounding down would buy fewer
        execute_order(create_db(":memory:"), req(paper=False, shares=12.3))
        assert sent[0]["amount"] == pytest.approx(5.44)

    def test_a_sell_still_sends_shares(
        self, sent: Sent, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(orders, "live_held_shares", lambda asset: (100.0, 0.0))
        execute_order(create_db(":memory:"), req(paper=False, action="sell", shares=15))
        assert sent[0]["amount"] == 15


def test_more_shares_than_requested_are_booked_and_audited(sent: Sent) -> None:
    """The book improved between the estimate and the match: the exchange gives
    26 shares for the 11.15 budget of 25. Book what the exchange says, and say so."""
    sent.resp.update(making_amount="11.15", taking_amount="26")
    db = create_db(":memory:")
    o = execute_order(db, req(paper=False, shares=25))
    assert o.shares == pytest.approx(26)
    (row,) = audits(db, "ORDER_OVERFILL")
    assert '"requested_shares": 25' in row[0] and '"filled_shares": 26' in row[0]
