"""AI-originated orders (agent, analyze) are judged by the AI policy INSIDE
execute_order(): valid research, fresh adaptive-Kelly cap, all six gates, approval."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from conftest import make_market, move_home
from pmbot.db import create_db
from pmbot.db.repo import get_open_positions
from pmbot.polymarket import clob_fees
from pmbot.polymarket.clob_fees import check_fee_schedule as real_check
from pmbot.polymarket.types import FeeParams
from pmbot.trading import ai_policy
from pmbot.trading.orders import OrderRejectedError, execute_order
from pmbot.utils.bot_config import set_bot_setting
from test_history import Prov, analyze, output
from test_paper_depth import req

BIDS = [("0.48", "1000")]
ASKS = [("0.52", "100000")]


def ai(**over: Any) -> Any:
    over.setdefault("source", "agent")
    over.setdefault("approved", True)
    return req(**over)


def audits(db: Any, type_: str) -> list[dict[str, Any]]:
    rows = db.execute(
        "SELECT payload FROM audit_log WHERE type = ? ORDER BY id", (type_,)
    ).fetchall()
    return [json.loads(r[0]) for r in rows]


@pytest.fixture
def home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    move_home(monkeypatch, tmp_path)
    return tmp_path


@pytest.fixture
def prov(monkeypatch: pytest.MonkeyPatch) -> Prov:
    import pmbot.research as research

    p = Prov(output())  # P(yes) = 0.6
    monkeypatch.setattr(research, "create_research_provider", lambda model=None: p)
    return p


@pytest.fixture
def researched(home: Path, prov: Prov, stub_book: Any) -> Any:
    stub_book(BIDS, ASKS)
    db = create_db(":memory:")
    analyze(db)  # stores a fresh report: P(yes) = 0.6 against a 0.5 market
    return db


def test_manual_cli_order_needs_no_research(stub_book: Any) -> None:
    stub_book(BIDS, ASKS)
    db = create_db(":memory:")
    assert execute_order(db, req(shares=10)).status == "matched"


def test_agent_order_without_research_is_refused_and_audited(
    stub_book: Any,
) -> None:
    stub_book(BIDS, ASKS)
    db = create_db(":memory:")
    with pytest.raises(OrderRejectedError, match="No research report"):
        execute_order(db, ai(shares=10))
    assert audits(db, "ORDER_BLOCKED")[-1]["source"] == "agent"
    assert get_open_positions(db, True) == []


def test_ai_order_without_approval_is_refused(researched: Any) -> None:
    with pytest.raises(OrderRejectedError, match="approval"):
        execute_order(researched, ai(shares=10, approved=False))


def test_ai_order_within_the_fresh_kelly_cap_is_placed(researched: Any) -> None:
    o = execute_order(researched, ai(shares=10))
    assert o.status == "matched"
    decision = audits(researched, "AI_POLICY")[-1]
    assert decision["allowed"] and decision["kelly_side"] == "yes"
    assert all(c["passed"] for c in decision["gate"])
    # the ledger records the report's probability even though the agent sent none
    assert get_open_positions(researched, True)[0]["model_prob_at_entry"] == 0.6


def test_analyze_source_is_held_to_the_same_policy(researched: Any) -> None:
    assert execute_order(researched, ai(shares=10, source="analyze")).ok
    with pytest.raises(OrderRejectedError, match="approval"):
        execute_order(researched, ai(shares=10, source="analyze", approved=False))


def test_more_than_the_kelly_cap_is_refused_not_shrunk(researched: Any) -> None:
    set_bot_setting("risk.max_position_pct", 0.02)  # Kelly ≈ $20 ≈ 38 shares
    with pytest.raises(OrderRejectedError, match="adaptive-Kelly cap"):
        execute_order(researched, ai(shares=60))
    assert get_open_positions(researched, True) == []


def test_the_kelly_cap_is_per_position_not_per_order(researched: Any) -> None:
    set_bot_setting("risk.max_position_pct", 0.02)  # Kelly ≈ $20 ≈ 38 shares
    execute_order(researched, ai(shares=30))
    with pytest.raises(OrderRejectedError, match="already held"):
        execute_order(researched, ai(shares=30))  # 60 in total > the cap
    assert get_open_positions(researched, True)[0]["shares"] == 30


def test_wrong_side_is_refused(researched: Any) -> None:
    with pytest.raises(OrderRejectedError, match="Kelly recommends YES"):
        execute_order(researched, ai(shares=10, side="no"))


def test_a_failed_gate_blocks_the_order(researched: Any) -> None:
    set_bot_setting("risk.max_positions", 0)
    with pytest.raises(OrderRejectedError, match="concentration"):
        execute_order(researched, ai(shares=10))


def test_a_report_the_market_has_moved_away_from_is_refused(
    researched: Any,
) -> None:
    moved = make_market(best_bid=0.57, best_ask=0.59, last_trade_price=0.58)
    with pytest.raises(OrderRejectedError, match="no longer valid"):
        execute_order(researched, ai(shares=10, market=moved))


def test_a_worst_case_price_without_edge_is_refused(researched: Any) -> None:
    with pytest.raises(OrderRejectedError, match="edge"):
        execute_order(researched, ai(shares=10, limit_price=0.58))


def test_ai_sell_is_held_to_universal_limits_only(researched: Any) -> None:
    execute_order(researched, ai(shares=10))
    set_bot_setting("risk.max_positions", 0)  # would fail the buy gate
    o = execute_order(researched, ai(shares=10, action="sell"))
    assert o.ok and get_open_positions(researched, True) == []


def test_agent_tool_marks_source_and_approval(
    researched: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    from types import SimpleNamespace as NS

    import pmbot.agent.tools as tools

    monkeypatch.setattr(tools, "resolve_market", lambda ref: make_market())
    ctx = NS(db=researched, paper=True, approve=lambda desc: True)
    out = tools._place_order(
        tools.OrderIn(
            market="will-x-happen",
            side="yes",
            action="buy",
            shares=10,
            limit_price=None,
        ),
        ctx,  # type: ignore[arg-type]
    )
    assert out["placed"] and audits(researched, "AI_POLICY")[-1]["source"] == "agent"
    assert "source" not in tools.OrderIn.model_fields


# Net Kelly: the fee schedule is checked against the CLOB, and the worst case is net.


def test_a_buy_is_refused_when_the_clob_disagrees(
    researched: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(ai_policy, "check_fee_schedule", real_check)
    monkeypatch.setattr(clob_fees, "clob_fee_params", lambda cid: FeeParams(0.02))
    with pytest.raises(OrderRejectedError, match="Fee schedule not verified"):
        execute_order(researched, ai(shares=10))  # Gamma says no fee
    assert not audits(researched, "AI_POLICY")[-1]["allowed"]


def test_a_buy_is_refused_when_the_fee_schedule_is_unknown(researched: Any) -> None:
    with pytest.raises(OrderRejectedError, match="Fee schedule not verified"):
        execute_order(researched, ai(shares=10, market=make_market(fee=None)))


def test_the_worst_case_price_is_judged_net_of_fees(researched: Any) -> None:
    # P(yes) = 0.6; bound 0.54 is 6pp gross, 3.5pp net of a 10% fee (min 5pp)
    assert execute_order(researched, ai(shares=10, limit_price=0.54)).ok
    with pytest.raises(OrderRejectedError, match="net of fees"):
        execute_order(
            researched,
            ai(shares=10, limit_price=0.54, market=make_market(fee=FeeParams(0.1))),
        )
