"""`pmbot fee-check`: the Gamma vs CLOB fee-schedule report (read-only)."""

from __future__ import annotations

from typing import Any

import pytest

from conftest import make_market
from pmbot.cli.parse_args import ArgError, parse_args
from pmbot.commands import fee_check
from pmbot.polymarket import clob_fees
from pmbot.polymarket.types import NO_FEES, FeeParams

CID = {k: "0x" + k * 64 for k in "abcde"}


@pytest.fixture
def markets(monkeypatch: pytest.MonkeyPatch) -> list[Any]:
    ms = [
        make_market(id="1", slug="match", condition_id=CID["a"], fee=FeeParams(0.02)),
        make_market(id="2", slug="free", condition_id=CID["b"], fee=NO_FEES),
        make_market(
            id="3",
            slug="differs",
            condition_id=CID["c"],
            fee=FeeParams(0.02),
            neg_risk=True,
        ),
        make_market(id="4", slug="unknown", condition_id=CID["d"], fee=None),
        make_market(id="5", slug="down", condition_id=CID["e"], fee=FeeParams(0.02)),
        make_market(id="6", slug="closed", closed=True),
    ]
    clob = {
        CID["a"]: FeeParams(0.02),
        CID["b"]: FeeParams(0.0, exponent=0.0),
        CID["c"]: FeeParams(0.02, exponent=2.0),
        CID["d"]: FeeParams(0.02),
    }

    def read(cid: str) -> FeeParams:
        if cid not in clob:
            raise TimeoutError("read timed out")
        return clob[cid]

    monkeypatch.setattr(fee_check, "list_top_markets", lambda **_: ms)
    monkeypatch.setattr(clob_fees, "clob_fee_params", read)
    return ms


def test_classifies_every_tradable_market(markets: list[Any]) -> None:
    r = fee_check.fee_check_report(10)
    assert r.checked == 5 and r.skipped_untradable == 1
    assert r.counts == {
        "match": 2,
        "mismatch": 1,
        "gamma_unknown": 1,
        "no_condition_id": 0,
        "clob_unavailable": 1,
    }
    assert r.sizable == 2 and r.charging == 1  # the zero-fee market is verified too
    by = {x.slug: x for x in r.rows}
    assert by["differs"].neg_risk and by["differs"].clob_exponent == 2.0
    assert by["unknown"].clob_rate is None  # not read: nothing to compare with
    assert "TimeoutError" in (by["down"].detail or "")


def test_the_order_path_uses_the_same_check(markets: list[Any]) -> None:
    # conftest stubs fee_schedule_mismatch for other tests; call the real one
    assert clob_fees.check_fee_schedule(markets[0]).verified
    assert clob_fees.check_fee_schedule(markets[2]).detail is not None


def test_render_lists_the_problems_only(markets: list[Any]) -> None:
    text = fee_check.render_fee_check(fee_check.fee_check_report(10))
    assert "2/5 (40%)" in text
    assert "MISMATCH" in text and "differs" in text and "unknown on Gamma" in text
    assert "| match " not in text and "│ match " not in text


def test_limit_is_bounded() -> None:
    with pytest.raises(ArgError):
        fee_check.handle_fee_check(parse_args(["fee-check", "--limit", "500"]))
