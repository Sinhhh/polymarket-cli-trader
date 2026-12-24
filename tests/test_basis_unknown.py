"""A live SELL may sell tokens the ledger has no cost basis for (bought in the
web UI, another bot, before pmbot). Their P&L is unknown: never booked as 0 or
dropped silently, but audited and shown next to today's realized P&L."""

from __future__ import annotations

import json
from typing import Any

import pytest

from pmbot.db import create_db
from pmbot.db.repo import realized_pnl_today, recent_trades
from pmbot.risk.mandate import mandate_status
from pmbot.trading.ledger import create_order, record_fill


def order(db: Any, action: str, shares: float) -> int:
    return create_order(
        db,
        {
            "market_id": "501",
            "asset_id": "yes-asset",
            "side": "yes",
            "action": action,
            "order_type": "limit",
            "requested_shares": shares,
            "limit_price": 0.5,
            "bound": 0.5,
            "mode": "live",
            "source": "cli",
        },
    )


def fill(db: Any, ref: int, shares: float, price: float, fid: str) -> Any:
    return record_fill(
        db, ref, fill_id=fid, shares=shares, price=price, price_source="x"
    )


def basis_audits(db: Any) -> list[dict[str, Any]]:
    rows = db.execute(
        "SELECT payload FROM audit_log WHERE type = 'BASIS_UNKNOWN'"
    ).fetchall()
    return [json.loads(r[0]) for r in rows]


def test_selling_more_than_the_ledger_holds() -> None:
    db = create_db(":memory:")
    fill(db, order(db, "buy", 50), 50, 0.40, "b1")
    booked = fill(db, order(db, "sell", 80), 80, 0.50, "s1")
    assert booked.realized_pnl == pytest.approx(
        50 * 0.10
    )  # only the shares with a basis
    assert recent_trades(db, 5, False)[0]["shares"] == 80  # the fill is booked whole
    (a,) = basis_audits(db)
    assert (
        a["shares"] == 80
        and a["shares_with_basis"] == 50
        and a["shares_without_basis"] == 30
    )
    s = mandate_status(db)
    assert s["shares_sold_without_basis_today"] == pytest.approx(30)
    assert realized_pnl_today(db, False) == pytest.approx(5)


def test_selling_with_no_local_position() -> None:
    db = create_db(":memory:")
    booked = fill(db, order(db, "sell", 40), 40, 0.50, "s1")
    assert booked.realized_pnl is None  # unknown, not 0
    (a,) = basis_audits(db)
    assert a["shares_without_basis"] == 40
    assert mandate_status(db)["shares_sold_without_basis_today"] == pytest.approx(40)


def test_a_sell_within_the_basis_is_not_flagged() -> None:
    db = create_db(":memory:")
    fill(db, order(db, "buy", 50), 50, 0.40, "b1")
    fill(db, order(db, "sell", 50), 50, 0.50, "s1")
    assert basis_audits(db) == []
    assert mandate_status(db)["shares_sold_without_basis_today"] == 0
