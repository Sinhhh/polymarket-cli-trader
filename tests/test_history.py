"""Point-in-time historical data collection (Backtesting Phase 1B)."""

from __future__ import annotations

import json
import os
import stat
from pathlib import Path
from typing import Any

import pytest

from conftest import make_market, move_home
from pmbot.db import create_db
from pmbot.history import events as hevents
from pmbot.history import store
from pmbot.history.versions import (
    DECISION_SETTING_PREFIXES,
    config_snapshot,
    prompt_hash,
    schema_hash,
    version_info,
)
from pmbot.polymarket.types import BookLevel, PmOrderBook, PmOutcome
from pmbot.research.types import ResearchOutput
from pmbot.utils.bot_config import set_bot_setting

METHODS = [
    {"method": "base_rate", "probability": 0.55, "note": "n"},
    {"method": "decomposition", "probability": 0.6, "note": "n"},
    {"method": "evidence", "probability": 0.62, "note": "n"},
]


def output(**over: Any) -> ResearchOutput:
    base: dict[str, Any] = {
        "probability_yes": 0.6,
        "confidence": "moderate",
        "evidence_grade": "B",
        "base_rate": "",
        "summary": "s",
        "resolution_notes": "",
        "drivers": [],
        "catalysts": [],
        "sources": [],
        "probability_low": 0.52,
        "probability_high": 0.68,
        "method_estimates": METHODS,
        "invalidation": ["x"],
    }
    base.update(over)
    return ResearchOutput(**base)


class Prov:
    name, model = "fake", "fake-1"

    def __init__(self, out: ResearchOutput | None = None) -> None:
        self.out = out or output()
        self.calls = 0

    def research(self, subject: Any) -> ResearchOutput:
        self.calls += 1
        return self.out


def book(
    asset: str,
    bids: list[tuple[float, float]],
    asks: list[tuple[float, float]],
    ts: float = 1_700_000_000.5,
) -> PmOrderBook:
    b = [BookLevel(p, s) for p, s in bids]
    a = [BookLevel(p, s) for p, s in asks]
    return PmOrderBook(
        asset_id=asset,
        bids=b,
        asks=a,
        best_bid=b[0].price if b else None,
        best_ask=a[0].price if a else None,
        mid=None,
        spread=round(a[0].price - b[0].price, 4) if a and b else None,
        timestamp=ts,
    )


BOOKS = {
    "yes-asset": book(
        "yes-asset",
        [(0.49 - i / 100, 100) for i in range(7)],
        [(0.51 + i / 100, 80) for i in range(7)],
        ts=1_700_000_001.0,
    ),
    "no-asset": book("no-asset", [(0.49, 50)], [(0.51, 40)], ts=1_700_000_002.0),
}


@pytest.fixture
def home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    move_home(monkeypatch, tmp_path)
    return tmp_path


@pytest.fixture
def prov(monkeypatch: pytest.MonkeyPatch) -> Prov:
    import pmbot.research as research

    p = Prov()
    monkeypatch.setattr(research, "create_research_provider", lambda model=None: p)
    return p


def analyze(db: Any, **kw: Any) -> Any:
    from pmbot.commands.analyze import analyze_market

    kw.setdefault("paper", True)
    market = kw.pop("market") if "market" in kw else make_market()
    return analyze_market(db, market, **kw)


def all_events(db: Any, type_: str) -> list[dict[str, Any]]:
    return store.events(db, type_)


class TestVersions:
    def test_hashes_are_stable_content_hashes(self) -> None:
        assert len(prompt_hash()) == 12 and len(schema_hash()) == 12
        assert prompt_hash() == prompt_hash()
        assert set(version_info()) == {
            "strategy",
            "pmbot",
            "prompt_hash",
            "schema_hash",
        }

    def test_config_snapshot_only_takes_listed_prefixes(self) -> None:
        snap = config_snapshot(DECISION_SETTING_PREFIXES)
        assert snap and all(k.startswith(DECISION_SETTING_PREFIXES) for k in snap)
        assert "model" not in snap and "paper.bankroll" not in snap


class TestForecastEvents:
    def test_one_forecast_per_research_generation(self, home: Path, prov: Prov) -> None:
        db = create_db(":memory:")
        first = analyze(db)
        second = analyze(db)  # same price → cached report
        assert prov.calls == 1 and second.report.from_cache
        forecasts = all_events(db, store.FORECAST)
        assert len(forecasts) == 1
        f = forecasts[0]["payload"]
        assert f["report_id"] == first.report.id
        assert f["p"] == 0.6 and f["p_low"] == 0.52 and f["p_high"] == 0.68
        assert [m["method"] for m in f["methods"]] == [
            "base_rate",
            "decomposition",
            "evidence",
        ]
        assert f["market_prob_at"] == 0.5 and f["category"] == "Politics"
        assert f["versions"]["prompt_hash"] == prompt_hash()
        assert f["v"] == 1 and f["provider"] == "fake" and f["grade"] == "B"

    def test_disabled_history_keeps_the_old_research_audit(
        self, home: Path, prov: Prov
    ) -> None:
        set_bot_setting("history.enabled", False)
        db = create_db(":memory:")
        analyze(db)
        [f] = all_events(db, store.FORECAST)
        assert set(f["payload"]) == {"provider", "model", "p", "grade"}
        assert all_events(db, store.DECISION) == []


class TestDecisionEvents:
    def test_decision_uses_the_report_actually_used(
        self, home: Path, prov: Prov
    ) -> None:
        db = create_db(":memory:")
        first = analyze(db)
        second = analyze(db, source="agent")
        d1, d2 = (e["payload"] for e in all_events(db, store.DECISION))
        assert d1["report_id"] == d2["report_id"] == first.report.id
        assert d1["report_from_cache"] is False and d2["report_from_cache"] is True
        assert d1["source"] == "cli" and d2["source"] == "agent"
        assert d1["mode"] == "paper"
        k = first.kelly
        assert k is not None
        assert d1["kelly"]["shares"] == k.shares
        assert d1["kelly"]["multiplier"] == k.multiplier
        assert d1["kelly"]["raw_fraction"] == k.fraction
        assert d1["kelly"]["multiplier_reasons"] == k.multiplier_reasons
        assert d1["edge"] == first.edge.edge  # type: ignore[union-attr]
        assert d1["bankroll"]["available"] == first.bankroll.available
        assert d1["risk_gate"]["passed"] == first.risk_gate.passed  # type: ignore[union-attr]
        assert d1["config"]["risk.kelly_multiplier"] == 0.5
        assert d1["versions"]["strategy"] and d1["config_hash"]
        assert d1["pit_ok"] is True and d1["data_at"] <= d1["decision_at"]
        assert second.report.id == first.report.id

    def test_rejections_are_listed(
        self, home: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        import pmbot.research as research

        p = Prov(
            output(probability_yes=0.95, probability_low=0.9, probability_high=0.97)
        )
        monkeypatch.setattr(research, "create_research_provider", lambda model=None: p)
        db = create_db(":memory:")
        analyze(db)
        [d] = all_events(db, store.DECISION)
        gate = d["payload"]["risk_gate"]
        assert gate["passed"] is False
        assert "sanity" in {x["name"] for x in gate["failed"]}

    def test_config_change_changes_the_recorded_values(
        self, home: Path, prov: Prov
    ) -> None:
        db = create_db(":memory:")
        analyze(db)
        set_bot_setting("risk.kelly_multiplier", 0.3)
        analyze(db)
        a, b = (e["payload"] for e in all_events(db, store.DECISION))
        assert b["config"]["risk.kelly_multiplier"] == 0.3
        assert a["config_hash"] != b["config_hash"]


class TestBookSnapshots:
    def test_snapshot_has_both_books_and_their_timestamps(
        self, home: Path, prov: Prov
    ) -> None:
        set_bot_setting("history.book_levels", 5)
        db = create_db(":memory:")
        fetched: list[str] = []

        def fetcher(asset: str) -> PmOrderBook:
            fetched.append(asset)
            return BOOKS[asset]

        analyze(db, book_fetcher=fetcher)
        assert fetched == ["yes-asset", "no-asset"]
        [d] = all_events(db, store.DECISION)
        sid = d["payload"]["snapshot_id"]
        snap = store.find_snapshot(sid)
        assert snap is not None and snap["context"] == "analyze"
        yes, no = snap["books"]["yes"], snap["books"]["no"]
        assert yes["asset_id"] == "yes-asset" and no["asset_id"] == "no-asset"
        assert (
            yes["exchange_ts"] == 1_700_000_001.0
            and no["exchange_ts"] == 1_700_000_002.0
        )
        assert len(yes["bids"]) == 5 and yes["levels_available"]["bids"] == 7
        assert yes["incomplete"] is False and no["incomplete"] is True
        assert (
            snap["quote"]["best_bid"] == 0.49
            and snap["quote"]["source"] == "polymarket-gamma"
        )
        assert d["payload"]["book_status"] == {"yes": "ok", "no": "ok"}
        # Books were fetched before the decision: point-in-time holds.
        assert max(yes["fetched_at"], no["fetched_at"]) <= d["payload"]["decision_at"]

    def test_book_errors_are_recorded_not_raised(self, home: Path, prov: Prov) -> None:
        set_bot_setting("history.book_levels", 5)
        db = create_db(":memory:")

        def boom(asset: str) -> PmOrderBook:
            raise TimeoutError("clob down")

        res = analyze(db, book_fetcher=boom)
        assert res.kelly is not None  # analyze itself is unaffected
        [d] = all_events(db, store.DECISION)
        assert d["payload"]["book_status"] == {"yes": "error", "no": "error"}
        snap = store.find_snapshot(d["payload"]["snapshot_id"])
        assert snap and "clob down" in snap["books"]["yes"]["error"]

    def test_books_priced_but_not_written_when_levels_is_zero(
        self, home: Path, prov: Prov
    ) -> None:
        db = create_db(":memory:")
        calls: list[str] = []
        d = analyze(
            db, book_fetcher=lambda a: calls.append(a) or BOOKS[a]
        )  # levels = 0
        assert calls == ["yes-asset", "no-asset"]  # sizing needs them
        assert d.kelly is not None and d.kelly.pricing_source == "clob"
        payload = all_events(db, store.DECISION)[0]["payload"]
        assert payload["snapshot_id"] is None and payload["book_status"] == {
            "yes": "ok",
            "no": "ok",
        }
        assert not (home / "snapshots").exists()

    def test_no_books_for_untradable_markets(self, home: Path, prov: Prov) -> None:
        db = create_db(":memory:")
        calls: list[str] = []
        set_bot_setting("history.book_levels", 5)
        d = analyze(
            db,
            market=make_market(accepting_orders=False),
            book_fetcher=lambda a: calls.append(a) or BOOKS[a],
        )
        assert calls == []
        assert (
            d.kelly is not None
            and d.kelly.shares == 0
            and "not accepting orders" in (d.kelly.skipped_reason or "")
        )
        assert all(
            e["payload"]["snapshot_id"] is None for e in all_events(db, store.DECISION)
        )

    def test_sizing_is_unchanged_by_recording(self, home: Path, prov: Prov) -> None:
        db = create_db(":memory:")
        with_history = analyze(db).kelly
        set_bot_setting("history.enabled", False)
        without = analyze(create_db(":memory:")).kelly
        assert with_history is not None and without is not None
        assert (with_history.shares, with_history.side) == (
            without.shares,
            without.side,
        )


class TestJsonl:
    def test_partial_last_line_is_isolated(self, home: Path) -> None:
        ts = 1_766_000_000
        assert store.append_snapshot({"snapshot_id": "a", "n": 1}, ts) is None
        path = store.books_dir() / f"{store._day(ts)}.jsonl"
        with open(path, "a") as f:
            f.write('{"snapshot_id": "broken", "n"')  # crash mid-write
        assert store.append_snapshot({"snapshot_id": "b", "n": 2}, ts) is None
        read = store.read_snapshot_file(path)
        assert [r["snapshot_id"] for r in read.records] == ["a", "b"]
        assert read.bad_lines == 1

    def test_files_are_private(self, home: Path) -> None:
        ts = 1_766_000_000
        store.append_snapshot({"snapshot_id": "a"}, ts)
        path = store.books_dir() / f"{store._day(ts)}.jsonl"
        assert stat.S_IMODE(os.stat(path).st_mode) == 0o600
        assert stat.S_IMODE(os.stat(store.books_dir()).st_mode) == 0o700

    def test_coexists_with_the_repl_history_file(self, home: Path) -> None:
        (home / "history").write_text("analyze x\n")  # the REPL history is a file
        assert store.append_snapshot({"snapshot_id": "a"}, 1_766_000_000) is None
        assert (home / "history").read_text() == "analyze x\n"

    def test_unknown_snapshot_id(self, home: Path) -> None:
        assert store.find_snapshot("nope") is None
        assert store.find_snapshot("20991231-abc") is None


def closed_market(**over: Any) -> Any:
    base: dict[str, Any] = {
        "closed": True,
        "active": False,
        "accepting_orders": False,
        "yes": PmOutcome("Yes", "yes-asset", 1.0),
        "no": PmOutcome("No", "no-asset", 0.0),
        "closed_time": "2026-12-01T10:00:00+00:00",
        "uma_resolution_status": "resolved",
    }
    base.update(over)
    return make_market(**base)


class TestResolution:
    def test_only_verified_outcomes_are_recorded(self) -> None:
        db = create_db(":memory:")
        assert (
            hevents.record_resolution(
                db, closed_market(uma_resolution_status="proposed"), True
            )
            == "unverified"
        )
        assert (
            hevents.record_resolution(
                db, closed_market(uma_resolution_status=None), True
            )
            == "unverified"
        )
        assert hevents.record_resolution(db, closed_market(), True) is None
        assert hevents.record_resolution(db, closed_market(), True) == "duplicate"
        [r] = all_events(db, store.RESOLUTION)
        p = r["payload"]
        assert p["outcome"] == "YES" and p["verification"] == "verified"
        assert p["closed_ts"] == 1_796_119_200  # 2026-12-01T10:00Z
        assert p["observed_at"] > p["closed_ts"]  # learned later than it happened

    def test_v2_resolution_status_counts(self) -> None:
        m = closed_market(uma_resolution_status=None, resolution_status="resolved")
        assert hevents.resolution_verification(m) == "verified"

    def test_settle_records_outcomes_of_forecasts_without_positions(
        self, home: Path, prov: Prov, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from pmbot.eval import settle
        from pmbot.polymarket.public import MarketFetch

        db = create_db(":memory:")
        analyze(db)  # forecast + edge, no position
        db.execute("DELETE FROM edge_history")  # only the report remains
        asked: list[list[str]] = []

        def fetch(ids: list[str], *, closed: bool | None) -> MarketFetch:
            asked.append(list(ids))
            m = closed_market()
            return MarketFetch(markets={m.id: m})

        monkeypatch.setattr(settle, "fetch_markets_by_ids", fetch)
        s = settle.sync_settlements(db)
        assert asked == [["501"]]
        assert s.resolutions_recorded == 1
        # Once recorded, the market is no longer asked about.
        settle.sync_settlements(db)
        assert asked[1] == []
        assert len(all_events(db, store.RESOLUTION)) == 1

    def test_unverified_close_labels_edges_but_is_not_recorded(
        self, home: Path, prov: Prov, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from pmbot.eval import settle
        from pmbot.polymarket.public import MarketFetch

        db = create_db(":memory:")
        analyze(db)
        m = closed_market(uma_resolution_status=None)
        monkeypatch.setattr(
            settle,
            "fetch_markets_by_ids",
            lambda ids, *, closed: MarketFetch(markets={m.id: m}),
        )
        s = settle.sync_settlements(db)
        assert s.edges_resolved == 1 and s.resolutions_unverified == 1
        assert all_events(db, store.RESOLUTION) == []


class TestScanSignals:
    def test_only_candidates_past_the_edge_filter(
        self, home: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from pmbot.commands import scan

        markets = [
            make_market(id="1", slug="a"),  # model 0.6 vs 0.5 → 10pp
            make_market(
                id="2", slug="b", best_bid=0.57, best_ask=0.59, last_trade_price=0.58
            ),  # 2pp
        ]
        p = Prov()
        monkeypatch.setattr(scan, "list_top_markets", lambda **_: markets)
        monkeypatch.setattr(scan, "create_research_provider", lambda model=None: p)
        db = create_db(":memory:")
        scan.run_scan(db, limit=5, min_edge=0.05, min_liquidity=0)
        sig = all_events(db, store.SCAN_SIGNAL)
        assert [e["market_id"] for e in sig] == ["1"]
        s = sig[0]["payload"]
        assert s["edge"] == pytest.approx(0.1) and s["pit_ok"] is True
        assert s["quote"]["best_bid"] == 0.49 and s["report_id"] is not None
        assert len(all_events(db, store.FORECAST)) == 2


def test_no_credentials_in_recorded_events(
    home: Path, prov: Prov, monkeypatch: pytest.MonkeyPatch
) -> None:
    key = "0x" + "1f" * 32
    monkeypatch.setenv("POLYMARKET_PRIVATE_KEY", key)
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-test-SECRET123")
    set_bot_setting("history.book_levels", 5)
    db = create_db(":memory:")
    analyze(db, book_fetcher=lambda a: BOOKS[a])
    blobs = [r[0] for r in db.execute("SELECT payload FROM audit_log").fetchall()]
    blobs += [p.read_text() for p in store.iter_snapshot_files()]
    text = "\n".join(blobs)
    assert (
        blobs and key not in text and "sk-ant" not in text and "SECRET123" not in text
    )
    json.loads(blobs[0])
