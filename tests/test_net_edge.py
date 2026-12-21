"""Edge net of fees: the scan edge at the market price, the analyze edge at the
sized fill (net Kelly), and where both are reported and recorded."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from conftest import make_market
from pmbot.db import create_db
from pmbot.history import store
from pmbot.polymarket.normalize import market_probability
from pmbot.polymarket.types import NO_FEES, BookLevel, FeeParams
from pmbot.research.edge import compute_edge, net_edge_at_fill
from pmbot.risk.kelly import kelly_on_books
from pmbot.trading.execution import walk_buy
from pmbot.trading.fees import fee_per_share, fill_fee, match_fee
from test_history import Prov, all_events, analyze, output

FEES = FeeParams(rate=0.02)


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


class TestFeePerShare:
    def test_is_the_unrounded_match_fee_of_one_share(self) -> None:
        assert fee_per_share(FEES, 0.5) == pytest.approx(0.005)
        assert fee_per_share(FEES, 0.1) == pytest.approx(0.0018)
        assert match_fee(FEES, shares=1000, price=0.1) == pytest.approx(
            1000 * fee_per_share(FEES, 0.1)
        )

    def test_maker_and_edges(self) -> None:
        assert fee_per_share(FEES, 0.5, "maker") == 0.0
        assert fee_per_share(FeeParams(0.02, taker_only=False), 0.5, "maker") == 0.005
        assert fee_per_share(FEES, 0.0) == fee_per_share(FEES, 1.0) == 0.0


class TestScanEdge:
    def test_net_is_gross_less_the_fee_at_the_market_price(self) -> None:
        m = make_market(fee=FeeParams(rate=0.1))
        mp = market_probability(m)
        assert mp is not None
        e = compute_edge(m, 0.6, "B")
        assert e is not None and e.fee_source == "estimated"
        assert e.fee_per_share == pytest.approx(0.1 * mp * (1 - mp))
        assert e.net_edge == pytest.approx(e.edge - 0.1 * mp * (1 - mp), abs=1e-4)
        assert e.signal == "underpriced"  # classified on the gross edge

    def test_a_negative_edge_moves_toward_zero(self) -> None:
        m = make_market(fee=FeeParams(rate=0.1))
        e = compute_edge(m, 0.3, "B")
        assert e is not None and e.edge < 0
        assert e.edge < e.net_edge < 0  # type: ignore[operator]

    def test_a_fee_larger_than_the_edge_leaves_zero_not_the_other_side(self) -> None:
        m = make_market(fee=FeeParams(rate=0.5))
        mp = market_probability(m)
        assert mp is not None
        e = compute_edge(m, mp + 0.03, "B")
        assert e is not None and e.net_edge == 0

    def test_unknown_schedule_is_unknown_not_gross(self) -> None:
        e = compute_edge(make_market(fee=None), 0.6, "B")
        assert e is not None
        assert e.net_edge is None and e.fee_per_share is None
        assert e.fee_source == "unknown"


ASKS = [BookLevel(0.51, 80), BookLevel(0.52, 80), BookLevel(0.53, 80)]


def sized(**over: Any) -> Any:
    kw: dict[str, Any] = {
        "model_prob": 0.6,
        "yes_asks": ASKS,
        "no_asks": [BookLevel(0.6, 100)],
        "bankroll": 1000,
        "multiplier": 0.5,
        "max_position_pct": 0.5,
        "min_edge": 0.05,
        "fee": NO_FEES,
    }
    return kelly_on_books(**{**kw, **over})


class TestAnalyzeEdge:
    """`net_edge_at_fill` reports what net Kelly sized: the fee is already in the
    Kelly edge, priced level by level on the shares it would buy."""

    def test_the_sized_fill_is_charged_level_by_level(self) -> None:
        k = sized(fee=FEES)
        assert k.shares > 80 and k.levels_used >= 2  # spans levels
        n = net_edge_at_fill(k)
        assert n is not None and n.basis == "sized_fill" and n.shares == k.shares
        est = walk_buy(ASKS, k.shares, max_price=k.limit_price)
        expected = fill_fee(FEES, [(s, p, "taker") for s, p in est.matches]).fee
        assert expected is not None and n.fee == pytest.approx(expected)
        assert n.gross_edge == pytest.approx(0.6 - est.gross_vwap)  # type: ignore[operator]
        assert n.net_edge == pytest.approx(
            0.6 - (est.gross_cost + expected) / k.shares, abs=1e-4
        )
        assert n.fee_source == "estimated"

    def test_without_a_size_the_fee_is_priced_at_the_best_ask(self) -> None:
        k = sized(fee=FEES, bankroll=0)
        assert k.shares == 0
        n = net_edge_at_fill(k)
        assert n is not None and n.basis == "best_ask" and n.fee is None
        assert n.gross_edge == pytest.approx(0.6 - 0.51)
        assert n.net_edge == pytest.approx(
            0.6 - 0.51 - fee_per_share(FEES, 0.51), abs=1e-4
        )

    def test_unknown_schedule(self) -> None:
        k = sized(fee=None)
        assert k.shares == 0
        n = net_edge_at_fill(k)
        assert n is not None and n.net_edge is None and n.fee_source == "unknown"
        assert n.gross_edge == pytest.approx(0.6 - 0.51)

    def test_no_kelly_no_net_edge(self) -> None:
        assert net_edge_at_fill(None) is None


class TestReportedAndRecorded:
    def test_analyze_sizes_net_of_fees_and_records_it(
        self, home: Path, prov: Prov
    ) -> None:
        from pmbot.commands.analyze import render_analyze

        db = create_db(":memory:")
        unknown = analyze(db, market=make_market(fee=None))
        free = analyze(db, market=make_market(fee=NO_FEES))
        d = analyze(db, market=make_market(fee=FEES))
        assert unknown.kelly.shares == 0  # no gross fallback
        assert "Fee schedule unknown" in " ".join(
            unknown.warnings + [unknown.kelly.skipped_reason or ""]
        )
        assert 0 < d.kelly.shares < free.kelly.shares  # the fee shrinks the size
        assert d.net_edge.basis == "sized_fill"
        assert d.net_edge.net_edge < d.net_edge.gross_edge
        assert d.net_edge.net_edge == round(d.kelly.executable_edge, 4)
        text = render_analyze(d)
        assert "net of fees" in text and "incl. est. fee" in text
        rec = [e["payload"] for e in all_events(db, store.DECISION)][-1]
        assert rec["net_edge"] == d.edge.net_edge
        assert rec["kelly_net"]["net_edge"] == d.net_edge.net_edge
        assert rec["kelly"]["edge_basis"] == "net"
        assert rec["market"]["fee_schedule"]["rate"] == FEES.rate

    def test_a_fee_that_eats_the_edge_is_not_sized_and_is_warned_about(
        self, home: Path, prov: Prov
    ) -> None:
        d = analyze(create_db(":memory:"), market=make_market(fee=FeeParams(rate=0.3)))
        assert d.kelly.shares == 0  # net Kelly: the fee leaves no edge to size
        assert any(w.startswith("Fees turn a") for w in d.warnings)

    def test_scan_rows_carry_the_net_edge(
        self, home: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from pmbot.commands import scan

        markets = [
            make_market(id="1", slug="a", fee=FEES),
            make_market(id="2", slug="b", fee=None),
        ]
        p = Prov(output())
        monkeypatch.setattr(scan, "list_top_markets", lambda **_: markets)
        monkeypatch.setattr(scan, "create_research_provider", lambda model=None: p)
        r = scan.run_scan(
            create_db(":memory:"), limit=5, min_edge=0.05, min_liquidity=0
        )
        by_id = {x.market_id: x for x in r.rows}
        assert by_id["1"].net_edge is not None and by_id["1"].net_edge < by_id["1"].edge
        assert by_id["2"].net_edge is None
        text = scan.render_scan(r)
        assert "Net" in text and "?" in text
