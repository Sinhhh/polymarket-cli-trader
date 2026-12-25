"""The freeze (roadmap v0.11.1 §10.3): the paper decisions made from fixed inputs
equal the ones stored in tests/data/replay_v4.json, and so do the prompts and the
default settings behind them.

A failure means a change would alter paper decisions. During an evidence epoch
that is not allowed. Otherwise bump STRATEGY_VERSION, write the file again with
PMBOT_UPDATE_REPLAY=1, and expect a new epoch."""

from __future__ import annotations

import json
import os
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace as NS
from typing import Any

import pytest

from conftest import make_market
from pmbot.history.versions import STRATEGY_VERSION, role_hashes, schema_hash
from pmbot.polymarket.public import set_public_client_for_tests
from pmbot.polymarket.types import FeeParams
from pmbot.utils.bot_config import DEFAULT_SETTINGS, is_guarded
from test_autonomy import cycle, db, home, markets, on, prov  # noqa: F401
from test_history import METHODS, output

FILE = Path(__file__).parent / "data" / "replay_v4.json"
Side = list[tuple[float, float]]
DEEP = 1e6

# name: (model probability and other answer fields, YES bids, YES asks, market fields)
CASES: dict[str, tuple[dict[str, Any], Side, Side, dict[str, Any]]] = {
    "clear-yes": ({}, [(0.49, DEEP)], [(0.51, DEEP)], {}),
    "clear-no": (
        {
            "probability_yes": 0.4,
            "probability_low": 0.33,
            "probability_high": 0.47,
        },
        [(0.49, DEEP)],
        [(0.51, DEEP)],
        {},
    ),
    "walks-the-book": (
        {"probability_yes": 0.66, "probability_low": 0.6, "probability_high": 0.7},
        [(0.49, 900)],
        [(0.51, 40), (0.53, 60), (0.55, 30), (0.6, 5000), (0.64, 9000)],
        {},
    ),
    "taker-fee": ({}, [(0.49, DEEP)], [(0.51, DEEP)], {"fee": FeeParams(rate=0.05)}),
    "fee-eats-the-edge": (
        {"probability_yes": 0.57},
        [(0.49, DEEP)],
        [(0.51, DEEP)],
        {"fee": FeeParams(rate=0.07)},
    ),
    "uncertain": (
        {
            "confidence": "low",
            "evidence_grade": "C",
            "probability_low": 0.4,
            "probability_high": 0.75,
        },
        [(0.49, DEEP)],
        [(0.51, DEEP)],
        {},
    ),
    "mostly-a-prior": ({"evidence_grade": "D"}, [(0.49, DEEP)], [(0.51, DEEP)], {}),
    "no-edge": (
        {"probability_yes": 0.52},
        [(0.49, DEEP)],
        [(0.51, DEEP)],
        {},
    ),
    "thin-volume": (
        {},
        [(0.49, DEEP)],
        [(0.51, DEEP)],
        {"volume_24h": 3000.0},
    ),
}
# The second cycle: what moved. Everything else stays as it was.
MOVES: dict[str, tuple[dict[str, Any], Side, Side]] = {
    "clear-yes": ({"probability_yes": 0.6}, [(0.66, DEEP)], [(0.68, DEEP)]),  # sell
    "clear-no": (
        {"probability_yes": 0.3, "probability_low": 0.2, "probability_high": 0.4},
        [(0.41, DEEP)],
        [(0.43, DEEP)],
    ),  # hold
}
COLUMNS = (
    "kind",
    "side",
    "shares",
    "status",
    "reason",
    "net_edge",
    "model_prob",
    "market_prob",
    "decision_vwap",
    "bound",
    "blocked",
    "retryable",
)


class World:
    """The markets, books and research answers, all fixed."""

    def __init__(self) -> None:
        self.answers = {n: c[0] for n, c in CASES.items()}
        self.books = {n: (c[1], c[2]) for n, c in CASES.items()}

    def market(self, name: str) -> Any:
        i = list(CASES).index(name)
        bids, asks = self.books[name]
        m = make_market(
            id=name,
            slug=name,
            category=f"c{i}",
            event_id=f"e{i}",
            best_bid=bids[0][0],
            best_ask=asks[0][0],
            last_trade_price=(bids[0][0] + asks[0][0]) / 2,
            **CASES[name][3],
        )
        return replace(
            m,
            yes=replace(m.yes, asset_id=f"{name}/yes"),
            no=replace(m.no, asset_id=f"{name}/no"),
        )

    def research(self, subject: Any) -> Any:
        base = {"method_estimates": METHODS}
        return output(**{**base, **self.answers[subject.market_id]})

    def order_book(self, **kw: Any) -> Any:
        name, side = next(iter(kw.values())).split("/")
        bids, asks = self.books[name]
        if side == "no":
            bids, asks = (
                [(round(1 - p, 4), s) for p, s in asks],
                [(round(1 - p, 4), s) for p, s in bids],
            )

        def levels(rows: Side) -> list[Any]:
            return [NS(price=str(p), size=str(s)) for p, s in rows]

        return NS(
            asset_id=f"{name}/{side}",
            timestamp=None,
            bids=levels(bids),
            asks=levels(asks),
        )


def made(db: Any, since: int) -> dict[str, Any]:  # noqa: F811
    """What was decided after decision `since`, by market."""
    return {
        f"{r['market_id']} {r['kind']}": {
            k: round(r[k], 6) if isinstance(r[k], float) else r[k] for k in COLUMNS
        }
        for r in db.execute(
            "SELECT * FROM autonomy_decisions WHERE id > ? ORDER BY market_id, id",
            (since,),
        )
    }


def replay(
    db: Any, prov: Any, monkeypatch: pytest.MonkeyPatch  # noqa: F811
) -> dict[str, Any]:
    world = World()
    monkeypatch.setattr(prov, "research", world.research)
    set_public_client_for_tests(NS(get_order_book=world.order_book))
    # Quotas wide enough that every case is decided on its own merits.
    on(autonomy__max_entries_per_cycle=20, autonomy__max_entries_per_day=20)
    out = {}
    last = 0
    for name in ("first cycle", "after the market moved"):
        if last:
            for n, (answer, bids, asks) in MOVES.items():
                world.answers[n], world.books[n] = answer, (bids, asks)
        markets(monkeypatch, *(world.market(n) for n in CASES))
        cycle(db)
        out[name] = made(db, last)
        last = db.execute("SELECT MAX(id) FROM autonomy_decisions").fetchone()[0]
    return out


def test_fixed_inputs_give_the_stored_decisions(
    db: Any, prov: Any, monkeypatch: pytest.MonkeyPatch  # noqa: F811
) -> None:
    got = {
        "strategy_version": STRATEGY_VERSION,
        "prompts": {**role_hashes(), "schema": schema_hash()},
        "guarded_defaults": {
            k: v for k, v in sorted(DEFAULT_SETTINGS.items()) if is_guarded(k)
        },
        "decisions": replay(db, prov, monkeypatch),
    }
    if os.environ.get("PMBOT_UPDATE_REPLAY"):
        FILE.parent.mkdir(exist_ok=True)
        FILE.write_text(json.dumps(got, indent=1, sort_keys=True) + "\n")
    assert got == json.loads(FILE.read_text())


def test_the_cases_cover_buys_refusals_and_exits() -> None:
    d = json.loads(FILE.read_text())["decisions"]
    first, second = d["first cycle"], d["after the market moved"]
    # The scan lists no market without an edge, so that one gets no decision.
    assert set(first) == {f"{n} entry" for n in CASES if n != "no-edge"}
    assert {r["status"] for r in first.values()} == {"filled", "skipped", "rejected"}
    assert {r["side"] for r in first.values()} == {"yes", "no"}
    assert second["clear-yes exit"]["status"] == "filled"
    assert "clear-no exit" not in second  # held
