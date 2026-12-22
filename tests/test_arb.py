"""v0.7.0 event intelligence: structural relations, basket pricing on real asks
with fees, and the read-only arb-scan."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from conftest import make_market
from pmbot.arb import scanner
from pmbot.arb.baskets import LegBook, basket_size, price_basket
from pmbot.arb.relations import classify_event
from pmbot.cli.parse_args import ArgError, parse_args
from pmbot.commands import arb_scan
from pmbot.db import create_db
from pmbot.polymarket import clob_fees
from pmbot.polymarket.types import (
    NO_FEES,
    BookLevel,
    FeeParams,
    PmEvent,
    PmOrderBook,
    PmOutcome,
)
from pmbot.trading.execution import walk_buy
from pmbot.trading.fees import fill_fee

FEES = FeeParams(rate=0.02)


def outcome(i: int, **over: Any) -> Any:
    kw: dict[str, Any] = {
        "id": str(100 + i),
        "slug": f"o{i}",
        "condition_id": "0x" + f"{i:02x}" * 32,
        "group_item_title": f"Outcome {i}",
        "neg_risk": True,
        "event_id": "9",
        "yes": PmOutcome("Yes", f"y{i}", 0.3),
        "no": PmOutcome("No", f"n{i}", 0.7),
    }
    return make_market(**{**kw, **over})


def event(n: int = 3, markets: list[Any] | None = None, **over: Any) -> PmEvent:
    kw: dict[str, Any] = {
        "id": "9",
        "slug": "ev",
        "title": "Event",
        "description": None,
        "category": None,
        "end_date": None,
        "active": True,
        "closed": False,
        "volume": 0.0,
        "volume_24h": 0.0,
        "liquidity": 0.0,
        "markets": markets if markets is not None else [outcome(i) for i in range(n)],
        "neg_risk": True,
        "neg_risk_augmented": False,
        "cumulative_markets": False,
    }
    return PmEvent(**{**kw, **over})


def leg(
    asks: list[tuple[float, float]], fee: FeeParams | None = NO_FEES, **kw: Any
) -> LegBook:
    return LegBook(
        market_id=kw.pop("market_id", "m"),
        label=kw.pop("label", "x"),
        asks=[BookLevel(p, s) for p, s in asks],
        fee=fee,
        **kw,
    )


class TestRelations:
    def test_a_plain_neg_risk_event_is_structural(self) -> None:
        rel = classify_event(event())
        assert rel.verified and rel.relation == "exactly_one" and not rel.reasons
        assert any("50-50" in r for r in rel.risks)

    @pytest.mark.parametrize(
        ("over", "reason"),
        [
            ({"neg_risk_augmented": True}, "augmented neg-risk"),
            ({"neg_risk_augmented": None}, "augmented flag not reported"),
            ({"neg_risk": False}, "not a neg-risk event"),
            ({"cumulative_markets": True}, "cumulative"),
        ],
    )
    def test_event_flags_that_break_exhaustiveness(
        self, over: dict[str, Any], reason: str
    ) -> None:
        rel = classify_event(event(**over))
        assert not rel.verified and any(reason in r for r in rel.reasons)

    @pytest.mark.parametrize(
        ("over", "reason"),
        [
            ({"closed": True}, "already closed"),
            ({"accepting_orders": False}, "not accepting orders"),
            ({"active": False}, "inactive"),
            ({"neg_risk": False}, "not flagged neg-risk"),
            ({"uma_resolution_status": "proposed"}, "resolution in progress"),
        ],
    )
    def test_one_outcome_that_breaks_it(
        self, over: dict[str, Any], reason: str
    ) -> None:
        ms = [outcome(0), outcome(1), outcome(2, **over)]
        rel = classify_event(event(markets=ms))
        assert not rel.verified and any(reason in r for r in rel.reasons)

    def test_a_single_outcome_is_nothing_to_compare(self) -> None:
        assert not classify_event(event(1)).verified

    def test_different_end_dates_are_a_risk_not_a_rejection(self) -> None:
        ms = [
            outcome(0, end_date="2027-01-01T00:00:00Z"),
            outcome(1, end_date="2027-06-01T00:00:00Z"),
        ]
        rel = classify_event(event(markets=ms))
        assert rel.verified and any("different dates" in r for r in rel.risks)


class TestBasketPricing:
    def test_yes_on_all_below_one_is_sized_on_the_shallowest_level(self) -> None:
        q = price_basket(
            "yes_all", [leg([(0.3, 100)]), leg([(0.3, 1000)]), leg([(0.3, 1000)])]
        )
        assert q.payoff == 1 and q.touch_gross_edge == pytest.approx(0.1)
        assert q.size == 100 and q.depth_limited  # the first leg ran out
        assert q.cost == pytest.approx(90) and q.profit == pytest.approx(10)
        assert q.edge_per_basket == pytest.approx(0.1)

    def test_the_walk_stops_where_the_summed_marginal_cost_reaches_the_payoff(
        self,
    ) -> None:
        legs = [leg([(0.3, 100), (0.4, 100)]), leg([(0.3, 1000)]), leg([(0.3, 1000)])]
        q = price_basket("yes_all", legs)
        assert q.size == 100 and not q.depth_limited  # 0.4 + 0.3 + 0.3 = 1: no edge
        assert basket_size([[(0.3, 50), (0.45, 50)], [(0.6, 100)]], 1.0) == (50, False)
        assert basket_size([[(0.3, 50), (0.35, 50)], [(0.6, 100)]], 1.0) == (100, True)

    def test_not_the_best_ask_alone(self) -> None:
        # The touch says +10¢, but only 10 shares are there; deeper levels lose.
        legs = [leg([(0.3, 10), (0.5, 1000)]), leg([(0.3, 1000)]), leg([(0.3, 1000)])]
        q = price_basket("yes_all", legs)
        assert q.touch_gross_edge == pytest.approx(0.1) and q.size == 10
        assert q.profit == pytest.approx(1.0)

    def test_fees_are_priced_per_level_and_can_remove_the_edge(self) -> None:
        legs = [leg([(0.32, 1000)], FEES) for _ in range(3)]
        q = price_basket("yes_all", legs)
        assert q.touch_gross_edge == pytest.approx(0.04)
        fee_unit = 3 * FEES.rate * 0.32 * 0.68
        assert q.touch_net_edge == pytest.approx(0.04 - fee_unit)
        assert q.size == 1000
        expected_fee = 3 * (
            fill_fee(
                FEES, [(s, p, "taker") for s, p in walk_buy(legs[0].asks, 1000).matches]
            ).fee
            or 0
        )
        assert q.fee == pytest.approx(expected_fee, abs=1e-5)
        assert q.profit == pytest.approx(1000 - 960 - expected_fee, abs=1e-4)
        heavy = price_basket(
            "yes_all", [leg([(0.32, 1000)], FeeParams(0.2)) for _ in range(3)]
        )
        assert heavy.touch_gross_edge == pytest.approx(0.04) and heavy.touch_net_edge < 0  # type: ignore[operator]
        assert heavy.size == 0 and heavy.profit is None

    def test_no_on_all_pays_n_minus_one(self) -> None:
        legs = [leg([(0.6, 100)]) for _ in range(4)]  # 2.4 for a payoff of 3
        q = price_basket("no_all", legs)
        assert q.payoff == 3 and q.size == 100 and q.profit == pytest.approx(60)

    def test_unknown_fee_is_not_sized_and_not_priced_gross(self) -> None:
        legs = [leg([(0.3, 100)]), leg([(0.3, 100)], fee=None), leg([(0.3, 100)])]
        q = price_basket("yes_all", legs)
        assert q.fee_source == "unknown" and q.size == 0 and q.profit is None
        assert q.touch_gross_edge == pytest.approx(0.1) and q.touch_net_edge is None
        q2 = price_basket(
            "yes_all",
            [leg([(0.3, 100)]) for _ in range(3)],
            fee_unknown_reason="bips set",
        )
        assert q2.size == 0 and "bips set" in (q2.note or "")

    def test_an_outcome_without_asks_blocks_the_basket(self) -> None:
        q = price_basket("yes_all", [leg([(0.3, 100)]), leg([]), leg([(0.3, 100)])])
        assert q.size == 0 and q.touch_cost is None and "no ask" in (q.note or "")

    def test_leg_risk_is_the_worst_one_missing_leg(self) -> None:
        q = price_basket(
            "yes_all", [leg([(0.2, 100)]), leg([(0.3, 100)]), leg([(0.4, 100)])]
        )
        # missing the cheapest leg (the 0.2 outcome wins): paid 70, receive 0
        assert q.leg_risk_pnl == pytest.approx(-70)
        n = price_basket("no_all", [leg([(0.6, 100)]) for _ in range(4)])
        # three NO legs filled (180 paid), the basket pays n − 2 = 2 per unit
        assert n.leg_risk_pnl == pytest.approx(200 - 180)

    def test_below_an_outcomes_minimum_size(self) -> None:
        q = price_basket(
            "yes_all", [leg([(0.3, 3)], min_order_size=5) for _ in range(3)]
        )
        assert q.size == 3 and q.below_min_size


def book(asset: str, asks: list[tuple[float, float]]) -> PmOrderBook:
    lv = [BookLevel(p, s) for p, s in asks]
    return PmOrderBook(
        asset, [], lv, None, lv[0].price if lv else None, None, None, None
    )


@pytest.fixture
def home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("PM_BOT_HOME", str(tmp_path))
    return tmp_path


@pytest.fixture
def scan_env(monkeypatch: pytest.MonkeyPatch, home: Path) -> dict[str, Any]:
    good = event(3, slug="good", id="9")
    aug = event(3, slug="aug", id="10", neg_risk_augmented=True)
    plain = event(2, slug="plain", id="11", neg_risk=False)
    events = {"good": good, "aug": aug, "plain": plain, "9": good}
    books = {f"y{i}": book(f"y{i}", [(0.3, 100)]) for i in range(3)}
    books |= {f"n{i}": book(f"n{i}", [(0.7, 100)]) for i in range(3)}
    calls: list[list[str]] = []

    def fetch(ids: list[str]) -> dict[str, PmOrderBook]:
        calls.append(ids)
        return {i: books[i] for i in ids if i in books}

    monkeypatch.setattr(scanner, "list_events", lambda **_: [good, aug, plain])
    monkeypatch.setattr(scanner, "resolve_event", lambda ref: events[ref])
    monkeypatch.setattr(scanner, "fetch_order_books", fetch)
    monkeypatch.setattr(clob_fees, "clob_fee_params", lambda cid: FeeParams(0.0))
    return {"calls": calls, "books": books}


class TestArbScan:
    def test_only_structural_events_are_priced(self, scan_env: dict[str, Any]) -> None:
        r = scanner.run_arb_scan(create_db(":memory:"), limit=10)
        assert (r.events_checked, r.neg_risk_events, r.structural, r.monitor) == (
            3,
            2,
            1,
            1,
        )
        good = r.rows[0]
        assert good.slug == "good" and good.recommendation == "monitor"
        assert (
            good.best == "yes_all"
            and good.yes_all
            and good.yes_all.profit == pytest.approx(10)
        )
        assert good.no_all and good.no_all.profit is None  # 2.1 for a payoff of 2
        aug = next(x for x in r.rows if x.slug == "aug")
        assert aug.yes_all is None and "augmented" in aug.why
        assert len(scan_env["calls"]) == 1  # books only for the verified event

    def test_an_unverified_leg_fee_leaves_the_basket_unsized(
        self, scan_env: dict[str, Any], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(clob_fees, "clob_fee_params", lambda cid: FeeParams(0.05))
        good = scanner.run_arb_scan(create_db(":memory:"), limit=10).rows[0]
        assert good.recommendation == "reject" and "fee unknown" in good.why
        assert (
            good.yes_all
            and good.yes_all.size == 0
            and good.yes_all.fee_source == "unknown"
        )

    def test_neg_risk_fee_bips_are_not_assumed(self, scan_env: dict[str, Any]) -> None:
        ev = event(3, slug="good", neg_risk_fee_bips=25.0)
        rel = classify_event(ev)
        row = scanner.price_event(ev, rel, scanner.datetime.now(scanner.UTC))
        assert row.recommendation == "reject" and "negRiskFeeBips" in row.why

    def test_a_scan_is_recorded_for_persistence(self, scan_env: dict[str, Any]) -> None:
        db = create_db(":memory:")
        scanner.run_arb_scan(db, limit=10)
        (payload,) = [
            json.loads(x[0])
            for x in db.execute("SELECT payload FROM audit_log WHERE type = 'ARB_SCAN'")
        ]
        assert [e["slug"] for e in payload["events"]] == ["good"]
        assert payload["events"][0]["yes_all"]["profit"] == pytest.approx(10)
        assert payload["unverified"] == 1

    def test_one_event_by_reference(self, scan_env: dict[str, Any]) -> None:
        r = scanner.run_arb_scan(create_db(":memory:"), event_ref="plain")
        assert r.neg_risk_events == 0 and "not neg-risk" in " ".join(r.warnings)

    def test_render(self, scan_env: dict[str, Any]) -> None:
        text = arb_scan.render_arb_scan(
            scanner.run_arb_scan(create_db(":memory:"), limit=10)
        )
        assert "1 structurally verified, 1 to monitor" in text
        assert "monitor" in text and "augmented neg-risk event" in text
        assert "never places an order" in text

    def test_limit_is_bounded(self) -> None:
        with pytest.raises(ArgError):
            arb_scan.handle_arb_scan(
                parse_args(["arb-scan", "--limit", "500"]), create_db(":memory:")
            )


def test_the_arb_package_never_touches_the_order_path() -> None:
    src = Path(scanner.__file__).parent
    for f in src.glob("*.py"):
        text = f.read_text()
        assert "execute_order" not in text.replace("`trading.orders.execute_order`", "")
        assert "trading.orders" not in text.replace(
            "`trading.orders.execute_order`", ""
        )
