"""Shadow review recording (Backtesting Phase 1C): `pmbot review --record`."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from conftest import make_market, move_home
from pmbot.cli.json_out import to_jsonable
from pmbot.cli.parse_args import parse_args
from pmbot.commands import review as review_mod
from pmbot.commands.review import build_review, handle_review, render_review
from pmbot.db import create_db
from pmbot.db.repo import apply_buy_fill
from pmbot.history import store
from pmbot.polymarket.types import PmOrderBook
from pmbot.research import store_research
from pmbot.research.types import ResearchOutput
from pmbot.utils.bot_config import set_bot_setting
from test_review import book, far_end, fill, report

OUTPUT = ResearchOutput(
    **{
        k: v
        for k, v in report().model_dump().items()
        if k in ResearchOutput.model_fields
    }
)


class Prov:
    name, model = "fake", "fake-1"


@pytest.fixture
def env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    move_home(monkeypatch, tmp_path)
    set_bot_setting("history.book_levels", 5)
    state: dict[str, Any] = {"bid": 0.6, "orders": 0, "books": []}
    market = make_market(
        end_date=far_end(), best_bid=0.59, best_ask=0.61, last_trade_price=0.6
    )

    def fake_fetch(ids: list[str], *, closed: bool | None) -> Any:
        from pmbot.polymarket.public import MarketFetch

        return MarketFetch({i: market for i in ids if i == market.id}, [])

    def fake_book(asset_id: str) -> PmOrderBook:
        state["books"].append(asset_id)
        b = book([(state["bid"], 1000)], asset_id)
        b.timestamp = 1_797_000_000.0 + len(
            state["books"]
        )  # new exchange time per fetch
        return b

    def no_orders(*a: Any, **k: Any) -> Any:
        state["orders"] += 1
        raise AssertionError("review must never place an order")

    import pmbot.trading.orders as orders

    monkeypatch.setattr(review_mod, "fetch_markets_by_ids", fake_fetch)
    monkeypatch.setattr(review_mod, "fetch_order_book", fake_book)
    monkeypatch.setattr(orders, "execute_order", no_orders)
    db = create_db(":memory:")
    # A fresh cached report for the market (made at the current price).
    state["report"] = store_research(db, market, Prov(), OUTPUT, 0.6)  # type: ignore[arg-type]
    state["db"] = db
    return state


def run(db: Any, *argv: str) -> Any:
    return handle_review(parse_args(["review", *argv]), db, "--live" not in argv)


def observations(db: Any) -> list[dict[str, Any]]:
    return [
        e["payload"] | {"_id": e["id"]}
        for e in store.events(db, store.REVIEW_OBSERVATION)
    ]


class TestShadowReview:
    def test_disabled_by_default(self, env: dict[str, Any]) -> None:
        db = env["db"]
        apply_buy_fill(db, fill())
        run(db, "--paper")
        assert observations(db) == []
        assert list(store.iter_snapshot_files()) == []

    def test_records_every_position(self, env: dict[str, Any]) -> None:
        db = env["db"]
        apply_buy_fill(db, fill())
        apply_buy_fill(db, fill(side="no", asset_id="no-asset", price=0.4))
        res = run(db, "--paper", "--record")
        obs = observations(db)
        assert len(obs) == 2 and {o["side"] for o in obs} == {"yes", "no"}
        assert len({o["run_id"] for o in obs}) == 1
        yes = next(o for o in obs if o["side"] == "yes")
        assert yes["report_id"] == env["report"].id and yes["position_id"] is not None
        assert yes["mode"] == "paper" and yes["action"] in (
            "HOLD",
            "WATCH",
            "REASSESS",
            "EXIT",
        )
        assert yes["model_prob_held"] == pytest.approx(OUTPUT.probability_yes)
        assert yes["hold_edge"] == pytest.approx(OUTPUT.probability_yes - 0.6)
        assert yes["prob_low_held"] == OUTPUT.probability_low
        assert yes["liquidatable_shares"] == 100 and yes["slippage_assumption"] == 0.02
        assert yes["pit_ok"] is True and yes["data_at"] <= yes["decision_at"]
        assert yes["versions"]["strategy"] and "review.min_hold_edge" in yes["config"]
        assert yes["unchanged_since_prev"] is False and yes["prev_event_id"] is None
        snap = store.find_snapshot(yes["snapshot_id"])
        assert snap and snap["context"] == "review"
        assert snap["books"]["yes"]["bids"] == [[0.6, 1000]]
        assert any("Recorded 2 review observation(s)" in n for n in res.data.notes)
        assert env["orders"] == 0

    def test_repeated_observations_are_kept_and_marked(
        self, env: dict[str, Any]
    ) -> None:
        db = env["db"]
        apply_buy_fill(db, fill())
        run(db, "--paper", "--record")
        run(db, "--paper", "--record")
        env["bid"] = 0.55
        run(db, "--paper", "--record")
        first, second, third = observations(db)
        assert first["run_id"] != second["run_id"]
        # Unchanged although the exchange timestamp moved: content is compared.
        assert second["book_at"] != first["book_at"]
        assert (
            second["unchanged_since_prev"] is True
            and second["prev_event_id"] == first["_id"]
        )
        assert (
            third["unchanged_since_prev"] is False
            and third["prev_event_id"] == second["_id"]
        )

    def test_modes_are_separate(self, env: dict[str, Any]) -> None:
        db = env["db"]
        apply_buy_fill(db, fill())
        apply_buy_fill(db, fill(paper=False))
        run(db, "--paper", "--record")
        run(db, "--live", "--record")
        obs = observations(db)
        assert [o["mode"] for o in obs] == ["paper", "live"]
        assert obs[1]["prev_event_id"] is None  # not chained to the paper position
        assert (
            "live fills since the last `pmbot sync` are not in the ledger"
            in obs[1]["data_warnings"]
        )

    def test_output_unchanged_apart_from_the_note(self, env: dict[str, Any]) -> None:
        db = env["db"]
        apply_buy_fill(db, fill())
        plain = run(db, "--paper")
        recorded = run(db, "--paper", "--record")
        assert plain.human == render_review(build_review(db, paper=True))
        a, b = to_jsonable(plain.data), to_jsonable(recorded.data)

        def strip(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
            times = ("book_at", "last_change_at")
            return [{k: v for k, v in r.items() if k not in times} for r in rows]

        assert strip(a["rows"]) == strip(b["rows"])
        assert [n for n in b["notes"] if not n.startswith("Recorded")] == a["notes"]

    def test_data_quality_warnings(self, env: dict[str, Any]) -> None:
        db = env["db"]
        apply_buy_fill(db, fill(shares=2000))  # more than the 1000 bid
        run(db, "--paper", "--record")
        [o] = observations(db)
        assert any("absorb only 1000/2000" in w for w in o["data_warnings"])


def test_parser_accepts_record() -> None:
    a = parse_args(["review", "--paper", "--record", "--json"])
    assert a.command == "review" and a.record and a.paper and a.json
    assert parse_args(["review"]).record is False
