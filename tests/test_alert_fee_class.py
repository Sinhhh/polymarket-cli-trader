"""Scan alerts are raised on the gross edge (a price gap worth a look), but each
one says what is left after the estimated taker fee (review 3.7): 'net' (still
above the alert threshold after fees), 'gross_only' (fees eat it below), or
'fee_unknown' (no fee schedule: no conclusion)."""

from __future__ import annotations

import pytest

from conftest import make_market
from pmbot.cli.parse_args import parse_args
from pmbot.commands import scan
from pmbot.commands.misc import handle_alerts
from pmbot.db import create_db
from pmbot.db.schema import SCHEMA_VERSION
from pmbot.polymarket.types import FeeParams
from pmbot.research.edge import alert_fee_class
from test_history import Prov, output


@pytest.mark.parametrize(
    ("edge", "net", "cls"),
    [
        (0.10, 0.08, "net"),
        (-0.10, -0.08, "net"),
        (0.06, 0.03, "gross_only"),
        (0.10, None, "fee_unknown"),
    ],
)
def test_classes(edge: float, net: float | None, cls: str) -> None:
    assert alert_fee_class(edge, net, 0.05) == cls


def test_scan_alerts_carry_the_net_edge_and_class(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    markets = [
        make_market(id="1", slug="cheap", fee=FeeParams(rate=0.02)),
        make_market(id="2", slug="dear", fee=FeeParams(rate=0.5)),  # fee eats the edge
        make_market(id="3", slug="unknown", fee=None),
    ]
    prov = Prov(
        output(probability_yes=0.6, probability_low=0.55, probability_high=0.65)
    )
    monkeypatch.setattr(scan, "list_top_markets", lambda **_: markets)
    monkeypatch.setattr(scan, "create_research_provider", lambda model=None: prov)
    db = create_db(":memory:")
    scan.run_scan(db, limit=5, min_edge=0.0, min_liquidity=0)
    rows = {
        r[0]: r[1:]
        for r in db.execute("SELECT slug, fee_class, net_edge FROM alerts").fetchall()
    }
    assert rows["cheap"][0] == "net" and rows["cheap"][1] < 0.1
    assert rows["dear"][0] == "gross_only"
    assert rows["unknown"] == ("fee_unknown", None)
    text = handle_alerts(parse_args(["alerts"]), db).human
    assert "after fees" in text and "fee unknown" in text and "fees eat it" in text


def test_schema_version() -> None:
    assert SCHEMA_VERSION >= 6
