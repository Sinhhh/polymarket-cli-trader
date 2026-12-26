"""Strategy v4.1 (docs/roadmap/p3-evidence-plan-2.md §9): categories from tags,
crypto price markets left out, the account at the start of an evidence epoch, and no
manual paper orders during one."""

from __future__ import annotations

import json
import sqlite3
import threading
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace as NS
from typing import Any

import pytest

from conftest import make_market
from pmbot.autonomy import epochs as ep
from pmbot.autonomy import evidence as ev
from pmbot.autonomy import steps as auto
from pmbot.autonomy.status import autonomy_status, render_autonomy
from pmbot.cli.parse_args import parse_args
from pmbot.commands import scan
from pmbot.commands.evidence import handle_evidence
from pmbot.db import create_db, now_sec
from pmbot.db.repo import get_latest_snapshot, get_open_positions, realized_pnl_today
from pmbot.history.versions import STRATEGY_VERSION
from pmbot.polymarket import fresh
from pmbot.polymarket.categories import CATEGORIES, OTHER, asks_crypto_price
from pmbot.polymarket.normalize import normalize_event, normalize_market
from pmbot.polymarket.public import (
    MarketFetch,
    fetch_markets_by_ids,
    list_top_markets,
    resolve_market,
    set_public_client_for_tests,
)
from pmbot.risk.circuit_breaker import paper_epoch_start, take_snapshot
from pmbot.trading.bankroll import get_bankroll, paper_balance
from pmbot.trading.orders import (
    CommitRefusedError,
    OrderRejectedError,
    commit_prepared,
    execute_order,
    prepare_order,
)
from pmbot.utils.bot_config import set_bot_setting
from test_autonomy import (  # noqa: F401
    cycle,
    db,
    decisions,
    home,
    markets,
    on,
    prov,
    runtime_positions,
)
from test_paper_depth import req

REAL = {
    m["slug"]: m
    for m in json.loads(
        (Path(__file__).parent / "data" / "polymarket_tags.json").read_text()
    )["markets"]
}
PLAN = "d" * 64


def tag(label: str | None, slug: str | None = None) -> Any:
    return NS(label=label, slug=slug or (label or "").lower().replace(" ", "-") or None)


def raw(tags: Any, **over: Any) -> Any:
    return NS(**{"id": "1", "slug": "s", "question": "Q?", "tags": tags, **over})


def seen(*labels: str) -> Any:
    return normalize_market(raw([tag(x) for x in labels]))


def tagged(i: int, *labels: str) -> Any:
    """A market of its own, classified from these tags as a real one is."""
    m = seen(*labels)
    return make_market(
        id=str(700 + i),
        slug=f"t{i}",
        event_id=f"t{i}",
        tags=m.tags,
        category=m.category,
        asks_crypto_price=m.asks_crypto_price,
    )


class TestCategory:
    @pytest.mark.parametrize(
        ("slug", "category"),
        [
            ("us-strike-on-cuba-by-december-31", "Geopolitics"),
            ("epl-tot-bou-2026-12-26-total-2pt5", "Sports"),
            ("dota2-z10-spirit1-2026-12-26-game2", "Sports"),
            ("will-josh-allen-win-the-2026-nfl-mvp", "Sports"),  # no Sports tag
            ("clarity-act-signed-into-law-in-2026", "Crypto"),  # Politics comes first
            (
                "will-the-fed-increase-interest-rates-by-25-bps-after-the-january-2027-meeting-20260729233815506",
                "Economy",
            ),
            ("h200-average-rental-price-in-december-2026-above-5pt50", "Finance"),
            ("will-john-mcentee-win-the-2028-us-presidential-election", "Politics"),
            ("elon-musk-of-tweets-december-24-december-26-2026-115-139", "Politics"),
            ("avengers-doomsday-2nd-weekend-box-office-threshold-54", "Culture"),
            (
                "will-there-be-at-least-10000-measles-cases-in-the-us-in-2026-418-668-617-245-787-217",
                "Science",
            ),
            ("will-openai-rename-itself-to-opensi", "Tech"),
        ],
    )
    def test_real_markets(self, slug: str, category: str) -> None:
        m = REAL[slug]
        for tags in (m["tags"], m["tags"][::-1]):  # their order decides nothing
            assert normalize_market(raw(tags)).category == category

    def test_what_is_not_known_is_other(self) -> None:
        for tags in ([tag("Venezuela")], [], None, [NS(name="Sports")], "Sports"):
            assert normalize_market(raw(tags)).category == OTHER
        # Only the tags count, not a category field nobody defined.
        assert normalize_market(raw([], category="Sports")).category == OTHER
        assert OTHER not in [name for name, _ in CATEGORIES]

    def test_every_read_asks_for_the_tags(self) -> None:
        asked: list[dict[str, Any]] = []
        market = raw([tag("Politics")])

        class Pages(list[Any]):
            def first_page(self) -> Any:
                return self[0]

        def answer(kw: dict[str, Any], got: Any) -> Any:
            asked.append(kw)
            return got

        page = NS(items=[market])
        set_public_client_for_tests(
            NS(
                list_markets=lambda **kw: answer(kw, Pages([page])),
                get_market=lambda **kw: answer(kw, market),
            )
        )
        list_top_markets(limit=1)
        fetch_markets_by_ids(["1"], closed=False)
        for ref in ("some-slug", "12345", "0x" + "ab" * 32):
            assert resolve_market(ref).category == "Politics"
        assert len(asked) == 5 and all(kw.get("include_tag") is True for kw in asked)

    def test_a_market_inside_an_event_takes_the_events_tags(self) -> None:
        e = normalize_event(raw([tag("Politics")], markets=[raw([])]))
        assert (e.category, e.markets[0].category) == ("Politics", "Politics")
        assert e.markets[0].asks_crypto_price is False


class TestCategoryLimit:
    def test_the_runtime_stops_at_the_limit(
        self, db: Any, monkeypatch: Any  # noqa: F811
    ) -> None:
        on(autonomy__max_entries_per_cycle=20, autonomy__max_entries_per_day=20)
        set_bot_setting("risk.max_per_category", 2)
        ms = [tagged(i, "Venezuela", "Geopolitics") for i in range(4)]
        markets(monkeypatch, *ms, tagged(9, "Politics"))
        cycle(db)
        cycle(db)
        got = [p["category"] for p in runtime_positions(db)]
        assert sorted(got) == ["Geopolitics", "Geopolitics", "Politics"]
        why = [d["reason"] for d in decisions(db, status="rejected")]
        assert why and all('Category "Geopolitics" already has 2' in w for w in why)

    @pytest.mark.parametrize("before", [None, OTHER])
    def test_other_is_limited_too(
        self, db: Any, monkeypatch: Any, before: str | None  # noqa: F811
    ) -> None:
        """Also with positions of an older pmbot, which have no category."""
        on(autonomy__max_entries_per_cycle=20, autonomy__max_entries_per_day=20)
        set_bot_setting("risk.max_per_category", 2)
        markets(monkeypatch, tagged(0, "Venezuela"), tagged(1, "something new"))
        cycle(db)
        db.execute("UPDATE positions SET category = ?", (before,))
        markets(monkeypatch, tagged(2, "Venezuela"))
        cycle(db)
        assert len(runtime_positions(db)) == 2

    @pytest.mark.parametrize(
        ("label", "name"), [("Politics", "Politics"), ("Venezuela", OTHER)]
    )
    def test_two_cycles_at_once_cannot_pass_it(
        self,
        label: str,
        name: str,
        home: Path,  # noqa: F811
        prov: Any,  # noqa: F811
        monkeypatch: Any,
        stub_book: Any,
    ) -> None:
        """Six orders, all prepared while nothing was held, commit together on
        connections of their own."""
        stub_book([("0.48", "1000")], [("0.52", "100000")])
        on()
        set_bot_setting("risk.max_per_category", 3)
        path = str(home / "polymarket-bot.db")
        main = create_db(path)
        ms = [tagged(i, label) for i in range(6)]
        markets(monkeypatch, *ms)
        scan.run_scan(main, limit=10, min_edge=0, min_liquidity=0)
        ready = [
            prepare_order(
                main, req(market=m, source="runtime", limit_price=0.52, shares=10)
            )
            for m in ms
        ]
        assert get_open_positions(main, True) == []
        gate, got = threading.Barrier(6), []

        def commit(p: Any) -> None:
            conn = create_db(path)
            gate.wait()
            for _ in range(20):
                try:
                    commit_prepared(conn, p)
                    got.append("bought")
                    return
                except CommitRefusedError as e:
                    if e.code not in ("db_busy", "lock_busy"):
                        got.append(str(e))
                        return

        threads = [threading.Thread(target=commit, args=(p,)) for p in ready]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        assert got.count("bought") == 3 == len(get_open_positions(main, True))
        assert sum(f'category "{name}" has 3 open' in g for g in got) == 3


class TestCryptoPrices:
    def test_real_markets(self) -> None:
        price = {
            s
            for s, m in REAL.items()
            if normalize_market(raw(m["tags"])).asks_crypto_price
        }
        assert price == {
            "will-bitcoin-reach-52pt5k-in-december-2026",
            "btc-updown-1d-1798218000",
            "bitcoin-above-50k-on-december-26-2026",
        }
        # Crypto, but not about a price; and a price, but not of a coin.
        for s in (
            "will-satoshi-move-any-bitcoin-in-2026",
            "clarity-act-signed-into-law-in-2026",
            "will-variational-launch-a-token-by-december-31-2026-577-621",
            "will-wti-dip-to-75-in-december-2026",
        ):
            assert normalize_market(raw(REAL[s]["tags"])).asks_crypto_price is False

    @pytest.mark.parametrize(
        ("tags", "want"),
        [
            ([tag("Crypto Prices")], True),
            ([tag("Politics"), tag("Crypto Prices"), tag("Sports")], True),
            ([tag("crypto prices ")], True),
            ([tag("Coin Quotes", "crypto-prices")], True),  # one of the two changed
            ([tag(None, "crypto-prices")], True),
            # The tag itself is gone, what goes with it is not.
            ([tag("Crypto"), tag("Hit Price")], True),
            ([tag("Crypto"), tag("Up or Down")], True),
            ([tag("Crypto"), tag("Multi Strikes")], True),
            ([tag("Crypto"), tag("Weekly"), tag("Recurring")], True),
            ([tag("Crypto"), tag("Price Milestone")], True),
            ([tag("Crypto"), tag("Price Comparison")], True),
            ([tag("Politics"), tag("Recurring")], False),
            # Similar words are not the tag.
            ([tag("Crypto"), tag("Crypto Prices Act")], False),
            ([tag("GPU Prices"), tag("Tech")], False),
            # Nothing to tell it from.
            ([], None),
            (None, None),
            ("Crypto Prices", None),
            ([NS(name="Crypto Prices")], None),
            ([tag("Politics"), NS(name="Crypto Prices")], None),
        ],
    )
    def test_the_rule(self, tags: Any, want: bool | None) -> None:
        assert asks_crypto_price(tags) is want
        assert normalize_market(raw(tags)).asks_crypto_price is want

    def test_a_market_nobody_classified_is_not_known(self) -> None:
        m = make_market()
        fields = {k: getattr(m, k) for k in m.__dataclass_fields__}
        del fields["asks_crypto_price"]
        assert type(m)(**fields).asks_crypto_price is None

    @pytest.mark.parametrize(
        ("labels", "why"),
        [
            (("Crypto", "Crypto Prices"), "crypto price"),
            ((), "no usable tags"),
        ],
    )
    def test_it_is_neither_researched_nor_bought(
        self,
        db: Any,  # noqa: F811
        prov: Any,  # noqa: F811
        monkeypatch: Any,
        labels: tuple[str, ...],
        why: str,
    ) -> None:
        on()
        markets(monkeypatch, tagged(0, *labels), tagged(1, "Crypto", "Satoshi"))
        r = cycle(db)
        (p,) = runtime_positions(db)
        assert p["slug"] == "t1"
        ctx = auto.current()
        (skipped,) = [s for s in ctx.scan.skipped if s["market"] == "t0"]
        assert why in skipped["reason"]
        assert db.execute("SELECT COUNT(*) FROM research_usage").fetchone()[0] == 1
        (step,) = [s for s in r.steps if s.name == "scan"]
        assert ("without usable tags" in (step.warning or "")) == (not labels)

    @pytest.mark.parametrize(
        ("labels", "again"), [(("Crypto Prices",), False), ((), True)]
    )
    @pytest.mark.parametrize("source", ["runtime", "agent", "analyze"])
    def test_the_order_itself_is_refused(
        self,
        db: Any,  # noqa: F811
        monkeypatch: Any,
        labels: tuple[str, ...],
        again: bool,
        source: str,
    ) -> None:
        """Researched while it looked harmless: the market read again before the
        order says otherwise, or says nothing."""
        ok = tagged(0, "Politics")
        markets(monkeypatch, ok)
        scan.run_scan(db, limit=10, min_edge=0, min_liquidity=0)
        if source == "runtime":
            on()
        now = replace(tagged(0, *labels))
        monkeypatch.setattr(fresh, "fetcher", lambda ids: MarketFetch({now.id: now}))
        with pytest.raises(OrderRejectedError, match="crypto price|usable tags") as e:
            prepare_order(
                db,
                req(
                    market=ok, source=source, approved=True, limit_price=0.52, shares=10
                ),
            )
        assert (type(e.value).__name__ == "ReadFailedError") == again

    def test_the_commit_checks_it_again(
        self, db: Any, monkeypatch: Any  # noqa: F811
    ) -> None:
        on()
        m = tagged(0, "Politics")
        markets(monkeypatch, m)
        scan.run_scan(db, limit=10, min_edge=0, min_liquidity=0)
        p = prepare_order(
            db, req(market=m, source="runtime", limit_price=0.52, shares=10)
        )
        for v in (True, None):
            bad = replace(p, req=replace(p.req, market=replace(m, asks_crypto_price=v)))
            with pytest.raises(CommitRefusedError):
                commit_prepared(db, bad)
        assert get_open_positions(db, True) == []

    def test_a_failed_read_buys_nothing(
        self, db: Any, monkeypatch: Any  # noqa: F811
    ) -> None:
        on()
        markets(monkeypatch, tagged(0, "Politics"))

        def down(ids: list[str]) -> Any:
            raise TimeoutError("gamma")

        monkeypatch.setattr(fresh, "fetcher", down)
        cycle(db)
        assert runtime_positions(db) == []

    def test_what_is_held_can_still_be_sold(
        self, db: Any, monkeypatch: Any  # noqa: F811
    ) -> None:
        m = tagged(0, "Politics")
        execute_order(db, req(market=m, shares=10))
        now = replace(tagged(0, "Crypto Prices"))
        monkeypatch.setattr(fresh, "fetcher", lambda ids: MarketFetch({now.id: now}))
        out = execute_order(
            db, req(market=now, action="sell", shares=10, source="agent", approved=True)
        )
        assert out.shares == 10


# --- the start of an evidence epoch --------------------------------------------------


@pytest.fixture
def plan(monkeypatch: pytest.MonkeyPatch) -> str:
    monkeypatch.setitem(ev.PLANS, PLAN, replace(ev.P3, strategy=STRATEGY_VERSION))
    return PLAN


def lost(db: Any, dollars: float) -> None:  # noqa: F811
    """A rehearsal that lost this much, today, and holds nothing now."""
    db.execute(
        "INSERT INTO positions (market_id, asset_id, side, shares, avg_price, paper, status, opened_at, closed_at,"
        " realized_pnl) VALUES ('old', 'a', 'yes', 0, 0.5, 1, 'closed', ?, ?, ?)",
        (now_sec() - 9, now_sec() - 9, -dollars),
    )
    db.execute(
        "INSERT INTO trades (timestamp, market_id, asset_id, side, action, shares, price, notional, order_type, paper, realized_pnl, status)"
        " VALUES (?, 'old', 'a', 'yes', 'sell', 1, 0.5, 0.5, 'market', 1, ?, 'matched')",
        (now_sec() - 9, -dollars),
    )


def started(db: Any) -> list[dict[str, Any]]:  # noqa: F811
    return [
        json.loads(r[0])
        for r in db.execute(
            "SELECT payload FROM audit_log WHERE type = 'AUTONOMY_EPOCH_STARTED' ORDER BY id"
        )
    ]


def state(db: Any) -> list[Any]:  # noqa: F811
    """Everything a start touches."""
    return [
        [tuple(r) for r in db.execute(f"SELECT * FROM {t}")]
        for t in ("autonomy_epochs", "risk_snapshots", "meta", "audit_log")
    ]


class TestStart:
    def test_the_mark_and_the_day_start_again_at_the_equity(
        self, db: Any, plan: str  # noqa: F811
    ) -> None:
        on(paper__bankroll=1500, mandate__max_notional_per_order=15)
        ep.sync_epoch(db)
        get_bankroll(db, True)
        lost(db, 90)
        get_bankroll(db, True)
        s = get_latest_snapshot(db, "paper")
        assert s and s["drawdown_current"] == pytest.approx(0.06)
        assert realized_pnl_today(db, True) == pytest.approx(-90)
        # Another rehearsal epoch starts nothing again.
        set_bot_setting("risk.max_positions", 9)
        ep.sync_epoch(db)
        assert paper_epoch_start(db) == 0

        set_bot_setting("autonomy.evidence_plan", plan)
        n = ep.sync_epoch(db)
        s = get_latest_snapshot(db, "paper")
        assert s and s["portfolio_value"] == pytest.approx(1410)
        assert (s["drawdown_current"], s["daily_pnl"]) == (0, 0)
        assert realized_pnl_today(db, True) == 0
        start = started(db)[-1]
        assert start["epoch_id"] == n
        assert start["account"] == {
            "equity": pytest.approx(1410),
            "cash": pytest.approx(1410),
            "open_positions": 0,
            "fees_unknown": 0,
            "bankroll": 1500,
            "max_order": 15,
            "max_order_share": pytest.approx(15 / 1410),
            "snapshot_id": s["id"],
        }
        # From here on both are measured from there, not from 1500.
        lost(db, 141)
        db.execute("UPDATE trades SET timestamp = ? WHERE id = 2", (now_sec() + 5,))
        b = get_bankroll(db, True)
        assert b.balance.portfolio_value == pytest.approx(1269)
        s = get_latest_snapshot(db, "paper")
        assert s and s["drawdown_current"] == pytest.approx(0.1)
        assert s["daily_pnl"] == pytest.approx(-141)
        assert realized_pnl_today(db, True) == pytest.approx(-141)
        before = state(db)
        assert ep.sync_epoch(db) == n and state(db) == before  # once

    def test_the_mandate_forgets_the_rehearsals_loss_of_the_day(
        self, db: Any, monkeypatch: Any, plan: str  # noqa: F811
    ) -> None:
        on(paper__bankroll=1500)
        lost(db, 60)  # beyond mandate.max_daily_loss
        markets(monkeypatch, tagged(0, "Politics"))
        cycle(db)
        assert runtime_positions(db) == []
        set_bot_setting("autonomy.evidence_plan", plan)
        cycle(db)
        assert len(runtime_positions(db)) == 1

    @pytest.mark.parametrize("fail_at", range(1, 13))
    def test_a_start_that_fails_changes_nothing(
        self, db: Any, plan: str, fail_at: int  # noqa: F811
    ) -> None:
        """Every write of the start fails in turn, as a full disk would make it."""
        on(paper__bankroll=1500)
        ep.sync_epoch(db)
        get_bankroll(db, True)
        lost(db, 90)
        get_bankroll(db, True)
        set_bot_setting("autonomy.evidence_plan", plan)
        before, writes = state(db), 0

        class Failing:
            def __getattr__(self, name: str) -> Any:
                return getattr(db, name)

            def _count(self, sql: str) -> None:
                nonlocal writes
                if sql.lstrip().upper().startswith(("INSERT", "UPDATE", "DELETE")):
                    writes += 1
                    if writes == fail_at:
                        raise sqlite3.OperationalError("disk I/O error")

            def execute(self, sql: str, *a: Any) -> Any:
                self._count(sql)
                return db.execute(sql, *a)

            def executemany(self, sql: str, *a: Any) -> Any:
                self._count(sql)
                return db.executemany(sql, *a)

        try:
            ep.sync_epoch(Failing())  # type: ignore[arg-type]
        except sqlite3.OperationalError:
            assert state(db) == before
            s = take_snapshot(db, paper_balance(db), "paper")
            assert s["drawdown_current"] == pytest.approx(0.06)
        else:
            assert writes < fail_at and fail_at > 5  # fewer writes than that
        assert ep.sync_epoch(db) == 2  # and the next cycle starts it

    def test_it_waits_until_nothing_is_open(
        self, db: Any, monkeypatch: Any, plan: str  # noqa: F811
    ) -> None:
        on()
        held = tagged(0, "Politics")
        markets(monkeypatch, held, tagged(1, "Sports"))
        set_bot_setting("autonomy.max_entries_per_cycle", 1)
        cycle(db)
        assert len(runtime_positions(db)) == 1
        set_bot_setting("autonomy.evidence_plan", plan)
        r = cycle(db)
        assert ep.open_epoch(db) is None and len(started(db)) == 1
        assert len(runtime_positions(db)) == 1  # nothing new is opened
        (step,) = [s for s in r.steps if s.name == "reconcile"]
        assert "1 paper position(s) still open" in (step.warning or "")
        # A manual sell is how the user can end the wait.
        shares = runtime_positions(db)[0]["shares"]
        side = runtime_positions(db)[0]["side"]
        market = next(
            m
            for m in (held, tagged(1, "Sports"))
            if m.id == runtime_positions(db)[0]["market_id"]
        )
        execute_order(db, req(market=market, side=side, action="sell", shares=shares))
        cycle(db)
        e = ep.open_epoch(db)
        assert e is not None and ep.evidence_plan(e["settings_json"]) == plan
        assert started(db)[-1]["account"]["open_positions"] == 0

    def test_no_order_gets_in_while_it_waits(
        self, db: Any, monkeypatch: Any, plan: str  # noqa: F811
    ) -> None:
        """Not even one prepared before the plan was set."""
        on()
        m = tagged(0, "Politics")
        markets(monkeypatch, m)
        scan.run_scan(db, limit=10, min_edge=0, min_liquidity=0)
        db.execute(
            "INSERT INTO positions (market_id, asset_id, side, shares, avg_price, paper, status, opened_at)"
            " VALUES ('x', 'a', 'yes', 0, 0.5, 1, 'open', 1)"
        )
        set_bot_setting("autonomy.evidence_plan", plan)
        ep.sync_epoch(db)
        with pytest.raises(OrderRejectedError, match="epoch"):
            commit_prepared(
                db,
                prepare_order(
                    db, req(market=m, source="runtime", limit_price=0.52, shares=10)
                ),
            )
        db.execute("UPDATE positions SET status = 'closed' WHERE market_id = 'x'")

    @pytest.mark.parametrize(
        ("hash_", "why"),
        [
            ("e" * 64, "does not know the plan"),
            (next(iter(ev.PLANS)), "is for strategy v4.0"),
        ],
    )
    def test_a_plan_that_does_not_fit_starts_nothing(
        self, db: Any, monkeypatch: Any, hash_: str, why: str  # noqa: F811
    ) -> None:
        on(autonomy__evidence_plan=hash_)
        markets(monkeypatch, tagged(0, "Politics"))
        r = cycle(db)
        assert ep.open_epoch(db) is None and runtime_positions(db) == []
        assert why in (r.steps[0].warning or "")


class TestReport:
    def test_it_says_what_the_epoch_started_with(
        self, db: Any, plan: str  # noqa: F811
    ) -> None:
        on(paper__bankroll=1500, mandate__max_notional_per_order=15)
        lost(db, 90)
        on(autonomy__evidence_plan=plan)
        ep.sync_epoch(db)
        want = (
            "$1,410.00 equity, $1,410.00 cash, 0 open position(s) · "
            "an order of $15 is 1.06% of it"
        )
        s = autonomy_status(db)
        assert s is not None and want in "\n".join(render_autonomy(s))
        out = handle_evidence(parse_args(["evidence"]), db)
        assert want in out.human and out.data.start["equity"] == pytest.approx(1410)

    def test_status_says_why_it_has_not_started(
        self, db: Any, plan: str  # noqa: F811
    ) -> None:
        execute_order(db, req(shares=10))
        on(autonomy__evidence_plan=plan)
        ep.sync_epoch(db)
        s = autonomy_status(db)
        assert s is not None
        text = "\n".join(render_autonomy(s))
        assert "has not started: 1 paper position(s) still open" in text
        assert "no epoch yet (waiting)" in text

    def test_a_drawdown_from_before_the_start_does_not_count(
        self, db: Any, monkeypatch: Any, plan: str  # noqa: F811
    ) -> None:
        """Not even one recorded in the same second."""
        import pmbot.autonomy.epochs as epochs_mod
        import pmbot.risk.circuit_breaker as breaker

        t = now_sec()
        monkeypatch.setattr(epochs_mod, "now_sec", lambda: t)
        monkeypatch.setattr(breaker, "now_sec", lambda: t)
        on(paper__bankroll=1500)
        get_bankroll(db, True)
        lost(db, 450)
        get_bankroll(db, True)
        s = get_latest_snapshot(db, "paper")
        assert s and s["drawdown_current"] == pytest.approx(0.3)
        on(autonomy__evidence_plan=plan)
        ep.sync_epoch(db)
        row = ep.open_epoch(db)
        assert row is not None
        assert ev.assess(db, row, ev.PLANS[plan], t + 60).status == "not due"


class TestNoManualOrders:
    @pytest.fixture
    def epoch(
        self, db: Any, monkeypatch: Any, plan: str  # noqa: F811
    ) -> dict[str, Any]:
        on(autonomy__evidence_plan=plan)
        markets(monkeypatch, tagged(0, "Politics"))
        cycle(db)
        return runtime_positions(db)[0]

    @pytest.mark.parametrize("source", ["cli", "agent", "analyze"])
    @pytest.mark.parametrize("action", ["buy", "sell"])
    @pytest.mark.parametrize("autonomy", [True, False])
    def test_paper_orders_are_refused(
        self,
        db: Any,  # noqa: F811
        epoch: dict[str, Any],
        source: str,
        action: str,
        autonomy: bool,
    ) -> None:
        """Also after autonomy.paper was turned off: the epoch ends at the next cycle."""
        set_bot_setting("autonomy.paper", autonomy)
        m = tagged(0, "Politics")
        with pytest.raises(OrderRejectedError, match="evidence epoch"):
            execute_order(
                db,
                req(
                    market=m,
                    side=epoch["side"],
                    action=action,
                    source=source,
                    approved=True,
                    shares=10,
                ),
            )

    def test_one_prepared_before_the_start_is_refused_too(
        self, db: Any, plan: str  # noqa: F811
    ) -> None:
        p = prepare_order(db, req(market=tagged(0, "Politics"), shares=10))
        on(autonomy__evidence_plan=plan)
        ep.sync_epoch(db)
        with pytest.raises(OrderRejectedError):
            commit_prepared(db, p)
        assert get_open_positions(db, True) == []

    def test_a_sell_prepared_before_the_start_is_refused_too(
        self, db: Any, monkeypatch: Any, plan: str  # noqa: F811
    ) -> None:
        """While the epoch waits, a manual sell is prepared and left. The position
        settles, the epoch starts, and the runtime buys the same market again."""
        m = tagged(0, "Politics")
        execute_order(db, req(market=m, shares=10))
        on(autonomy__evidence_plan=plan)
        assert ep.sync_epoch(db) is None
        left = prepare_order(db, req(market=m, action="sell", shares=10))
        execute_order(db, req(market=m, action="sell", shares=10))
        markets(monkeypatch, m)
        cycle(db)
        (held,) = runtime_positions(db)
        assert held["shares"] >= 10
        with pytest.raises(CommitRefusedError) as e:
            commit_prepared(db, left)
        assert e.value.code == "evidence_epoch"

    def test_the_runtime_still_sells(
        self, db: Any, epoch: dict[str, Any]  # noqa: F811
    ) -> None:
        out = execute_order(
            db,
            req(
                market=tagged(0, "Politics"),
                side=epoch["side"],
                action="sell",
                source="runtime",
                shares=epoch["shares"],
            ),
        )
        assert out.shares == epoch["shares"]
