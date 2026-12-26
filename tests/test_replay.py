"""The freeze (roadmap v0.11.1 §10.3): the paper decisions made from fixed inputs
equal the stored ones, and so do the prompts and the default settings behind them.

- tests/data/replay_v4_1.json: strategy v4.1. All of CASES and TAGGED, with the
  category of each market, what the scan left out, and every reason.
- tests/data/replay_v4.json: strategy v4.0, never written again. v4.1 changed what
  is decided because of a market's tags and nothing else, so on CASES, which do not
  depend on them, it still decides the same.

A failure means a change would alter paper decisions. During an evidence epoch
that is not allowed. Otherwise say for every changed decision why it changed (see
CHANGED), bump STRATEGY_VERSION, write a new file with PMBOT_UPDATE_REPLAY=1, have it
reviewed, and expect a new epoch."""

from __future__ import annotations

import json
import os
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace as NS
from typing import Any

import pytest

from conftest import make_market
from pmbot.autonomy.steps import current
from pmbot.history.versions import STRATEGY_VERSION, role_hashes, schema_hash
from pmbot.polymarket.normalize import normalize_market
from pmbot.polymarket.public import set_public_client_for_tests
from pmbot.polymarket.types import FeeParams
from pmbot.utils.bot_config import DEFAULT_SETTINGS, is_guarded
from test_autonomy import cycle, db, home, markets, on, prov  # noqa: F401
from test_history import METHODS, output
from test_strategy_v41 import REAL as REAL_MARKETS

REAL = {slug: m["tags"] for slug, m in REAL_MARKETS.items()}

DATA = Path(__file__).parent / "data"
FILE = DATA / "replay_v4_1.json"
V40 = DATA / "replay_v4.json"
SOURCE = (
    "Made with PMBOT_UPDATE_REPLAY=1 by tests/test_replay.py. Books, prices and research "
    "answers are invented there (CASES, TAGGED, MOVES). The tags of TAGGED are real: "
    "tests/data/polymarket_tags.json, read from gamma-api.polymarket.com on 2026-12-26."
)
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
YES, NO = [(0.49, DEEP)], [(0.51, DEEP)]
# Only in the v4.1 replay. name: (P(yes), the market whose real tags it has, or None
# for no tags). All have a clear edge: only their tags can keep them out.
TAGGED: dict[str, tuple[float, str | None]] = {
    "geo-1": (0.64, "us-strike-on-cuba-by-december-31"),
    "geo-2": (0.63, "us-strike-on-cuba-by-december-31"),
    "geo-3": (0.62, "us-strike-on-cuba-by-december-31"),
    "geo-4": (0.61, "us-strike-on-cuba-by-december-31"),
    "sports": (0.6, "epl-tot-bou-2026-12-26-total-2pt5"),
    "crypto-law": (0.6, "clarity-act-signed-into-law-in-2026"),
    "crypto-other": (0.6, "will-satoshi-move-any-bitcoin-in-2026"),
    "crypto-price": (0.6, "will-bitcoin-reach-52pt5k-in-december-2026"),
    "crypto-daily": (0.6, "btc-updown-1d-1798218000"),
    "oil-price": (0.6, "will-wti-dip-to-75-in-december-2026"),
    "no-tags": (0.6, None),
}
# Every decision v4.1 makes otherwise than v4.0 on these inputs, and why.
CHANGED = {
    "geo-4": 'Category "Geopolitics" already has 3 open positions (max 3)',
    "crypto-price": "it asks for a crypto price, which pmbot does not see",
    "crypto-daily": "it asks for a crypto price, which pmbot does not see",
    "no-tags": "no usable tags: Polymarket did not say whether it asks for a crypto price",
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

    def __init__(self, tagged: bool = False, read_tags: bool = True) -> None:
        self.read_tags = read_tags
        self.names = [*CASES, *(TAGGED if tagged else ())]
        self.answers = {n: c[0] for n, c in CASES.items()}
        self.books = {n: (c[1], c[2]) for n, c in CASES.items()}
        for n, (p, _) in TAGGED.items():
            self.answers[n], self.books[n] = {"probability_yes": p}, (YES, NO)

    def market(self, name: str) -> Any:
        i = self.names.index(name)
        bids, asks = self.books[name]
        m = make_market(
            id=name,
            slug=name,
            category=f"c{i}",
            event_id=f"e{i}",
            best_bid=bids[0][0],
            best_ask=asks[0][0],
            last_trade_price=(bids[0][0] + asks[0][0]) / 2,
            **(CASES[name][3] if name in CASES else {}),
        )
        if name in TAGGED and self.read_tags:
            slug = TAGGED[name][1]
            seen = normalize_market(NS(id=name, tags=REAL[slug] if slug else []))
            m = replace(
                m,
                tags=seen.tags,
                category=seen.category,
                asks_crypto_price=seen.asks_crypto_price,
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
    db: Any,  # noqa: F811
    prov: Any,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
    world: World,
) -> dict[str, Any]:
    """Two cycles: the decisions of each, by market, and what the scan left out."""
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
        now = {n: world.market(n) for n in world.names}
        markets(monkeypatch, *now.values())
        cycle(db)
        out[name] = {
            "decisions": made(db, last),
            "left out by the scan": {
                s["market"]: s["reason"] for s in current().scan.skipped
            },
            "category": {n: m.category for n, m in now.items()},
        }
        last = db.execute("SELECT MAX(id) FROM autonomy_decisions").fetchone()[0]
    return out


WIDE = {
    # Room for every case, so that only the tags decide on TAGGED.
    "paper__bankroll": 10_000,
    "mandate__max_total_exposure": 10_000,
    "risk__max_positions": 30,
    "autonomy__max_open_positions": 30,
}


def test_fixed_inputs_give_the_stored_decisions(
    db: Any, prov: Any, monkeypatch: pytest.MonkeyPatch  # noqa: F811
) -> None:
    on(**WIDE)
    got = {
        "source": SOURCE,
        "strategy_version": STRATEGY_VERSION,
        "prompts": {**role_hashes(), "schema": schema_hash()},
        "guarded_defaults": {
            k: v for k, v in sorted(DEFAULT_SETTINGS.items()) if is_guarded(k)
        },
        "settings": WIDE,
        "cycles": replay(db, prov, monkeypatch, World(tagged=True)),
    }
    if os.environ.get("PMBOT_UPDATE_REPLAY"):
        FILE.write_text(json.dumps(got, indent=1, sort_keys=True) + "\n")
    assert got == json.loads(FILE.read_text())


def test_what_does_not_depend_on_tags_is_decided_as_v4_0_did(
    db: Any, prov: Any, monkeypatch: pytest.MonkeyPatch  # noqa: F811
) -> None:
    old = json.loads(V40.read_text())
    got = replay(db, prov, monkeypatch, World())
    assert {k: v["decisions"] for k, v in got.items()} == old["decisions"]
    assert {**role_hashes(), "schema": schema_hash()} == old["prompts"]


def bought(cycle_: dict[str, Any]) -> set[str]:
    return {
        k.removesuffix(" entry")
        for k, d in cycle_["decisions"].items()
        if k.endswith(" entry") and d["status"] in ("filled", "partial")
    }


def test_every_changed_decision_is_explained(
    db: Any, prov: Any, monkeypatch: pytest.MonkeyPatch  # noqa: F811
) -> None:
    """v4.0 never saw a tag: no category was limited and no market left out. The
    markets it would have bought and v4.1 does not are those in CHANGED, each for the
    reason given there. Everything else is decided the same, to the last share."""
    on(**WIDE)
    v40 = replay(db, prov, monkeypatch, World(tagged=True, read_tags=False))
    v41 = json.loads(FILE.read_text())["cycles"]
    a, b = v40["first cycle"], v41["first cycle"]
    assert set(TAGGED) <= bought(a)
    assert bought(a) - bought(b) == set(CHANGED) and bought(b) <= bought(a)
    for name, why in CHANGED.items():
        decided = b["decisions"].get(f"{name} entry", {}).get("reason", "")
        assert why in (decided + b["left out by the scan"].get(name, ""))
    same = [k for k in a["decisions"] if k.removesuffix(" entry") not in CHANGED]
    assert {k: a["decisions"][k] for k in same} == {k: b["decisions"][k] for k in same}


def test_the_cases_cover_buys_refusals_and_exits() -> None:
    d = json.loads(FILE.read_text())["cycles"]
    first, second = (
        d[k]["decisions"] for k in ("first cycle", "after the market moved")
    )
    # The scan lists no market without an edge, so that one gets no decision, and
    # none of the markets it left out has one.
    left_out = set(d["first cycle"]["left out by the scan"])
    assert left_out == {"crypto-price", "crypto-daily", "no-tags"}
    assert set(first) == {
        f"{n} entry" for n in [*CASES, *TAGGED] if n not in {"no-edge", *left_out}
    }
    assert {r["status"] for r in first.values()} == {"filled", "skipped", "rejected"}
    assert {r["side"] for r in first.values()} == {"yes", "no"}
    assert second["clear-yes exit"]["status"] == "filled"
    assert "clear-no exit" not in second  # held
    seen = d["first cycle"]["category"]
    assert {n: seen[n] for n in TAGGED} == {
        **dict.fromkeys(("geo-1", "geo-2", "geo-3", "geo-4"), "Geopolitics"),
        **dict.fromkeys([n for n in TAGGED if n.startswith("crypto")], "Crypto"),
        "sports": "Sports",
        "oil-price": "Finance",
        "no-tags": "Other",
    }
