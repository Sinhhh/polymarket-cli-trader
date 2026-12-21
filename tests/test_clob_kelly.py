"""Depth-aware Kelly sizing on the CLOB books (Priority 0A)."""

from __future__ import annotations

import math
from pathlib import Path
from typing import Any

import pytest

from conftest import make_market
from pmbot.db import create_db
from pmbot.history import store
from pmbot.polymarket.types import NO_FEES, BookLevel, PmOrderBook
from pmbot.risk.kelly import kelly_core, kelly_on_books
from pmbot.trading.execution import kelly_optimal_shares, walk_buy
from pmbot.utils.bot_config import set_bot_setting
from test_history import Prov, analyze, output

# The example from the review: buying 100 shares is not done at 44¢.
LADDER = [
    BookLevel(0.44, 10),
    BookLevel(0.45, 20),
    BookLevel(0.47, 50),
    BookLevel(0.50, 200),
]


def lv(*pairs: tuple[float, float]) -> list[BookLevel]:
    return [BookLevel(p, s) for p, s in pairs]


def ob(
    asset: str, asks: list[BookLevel], bids: list[BookLevel] | None = None
) -> PmOrderBook:
    bids = bids or []
    return PmOrderBook(
        asset,
        bids,
        asks,
        bids[0].price if bids else None,
        asks[0].price if asks else None,
        None,
        None,
        1_700_000_000.0,
    )


def size(**over: Any) -> Any:
    kw: dict[str, Any] = {
        "model_prob": 0.6,
        "yes_asks": LADDER,
        "no_asks": lv((0.57, 1e6)),
        "bankroll": 1000.0,
        "multiplier": 1.0,
        "max_position_pct": 1.0,
        "min_edge": 0.05,
    }
    kw.update(over)
    return kelly_on_books(fee=NO_FEES, **kw)


def log_growth(q: float, asks: list[BookLevel], bankroll: float, n: float) -> float:
    est = walk_buy(asks, n)
    c = est.gross_cost
    filled = est.fillable_shares
    return q * math.log(bankroll - c + filled) + (1 - q) * math.log(bankroll - c)


class TestBookWalk:
    def test_vwap_over_levels(self) -> None:
        est = walk_buy(LADDER, 100)
        assert est.fillable_shares == 100 and est.unfilled_shares == 0
        assert est.gross_cost == pytest.approx(
            10 * 0.44 + 20 * 0.45 + 50 * 0.47 + 20 * 0.50
        )
        assert (
            est.gross_vwap == pytest.approx(est.gross_cost / 100)
            and est.gross_vwap > 0.46
        )
        assert (
            est.best_price == 0.44
            and est.marginal_price == 0.50
            and est.levels_used == 4
        )

    def test_not_enough_depth(self) -> None:
        est = walk_buy(lv((0.44, 10), (0.45, 5)), 100)
        assert est.fillable_shares == 15 and est.unfilled_shares == 85

    def test_price_and_cost_limits(self) -> None:
        assert walk_buy(LADDER, 100, max_price=0.45).fillable_shares == 30
        assert walk_buy(LADDER, 100, max_cost=4.4).fillable_shares == pytest.approx(10)

    def test_unsorted_input_is_walked_cheapest_first(self) -> None:
        assert walk_buy(list(reversed(LADDER)), 10).gross_vwap == pytest.approx(0.44)


class TestOptimalShares:
    def test_one_level_matches_the_kelly_formula(self) -> None:
        n = kelly_optimal_shares(0.6, lv((0.44, 1e9)), 1000)
        assert n * 0.44 == pytest.approx(1000 * (0.6 - 0.44) / (1 - 0.44))

    def test_maximizes_log_growth_on_a_ladder(self) -> None:
        n = kelly_optimal_shares(0.6, LADDER, 1000)
        best = log_growth(0.6, LADDER, 1000, n)
        for other in (n * 0.9, n * 1.1, n - 1, n + 1, 50.0, 280.0):
            assert log_growth(0.6, LADDER, 1000, max(other, 0)) <= best + 1e-12
        # Brute force over a fine grid agrees.
        grid = max(
            (log_growth(0.6, LADDER, 1000, k / 10), k / 10) for k in range(0, 2801)
        )
        assert n == pytest.approx(grid[1], abs=0.1)

    def test_never_buys_at_or_above_the_win_probability(self) -> None:
        assert kelly_optimal_shares(0.6, lv((0.6, 100), (0.7, 100)), 1000) == 0
        n = kelly_optimal_shares(0.6, lv((0.5, 1), (0.61, 1e6)), 1000)
        assert n == 1  # takes the cheap level, stops before the dear one


class TestKellyOnBooks:
    @pytest.mark.parametrize("q", [0.55, 0.62, 0.7, 0.3])
    @pytest.mark.parametrize("mult", [1.0, 0.5, 0.25])
    def test_flat_deep_book_equals_the_gamma_formula(
        self, q: float, mult: float
    ) -> None:
        kw: dict[str, Any] = {
            "model_prob": q,
            "bankroll": 1000.0,
            "multiplier": mult,
            "max_position_pct": 0.1,
            "min_edge": 0.05,
            "liquidity_haircut": 0.5,
            "min_order_size": 5.0,
        }
        old = kelly_core(fee=NO_FEES, yes_ask=0.48, no_ask=0.53, **kw)
        new = kelly_on_books(
            fee=NO_FEES, yes_asks=lv((0.48, 1e9)), no_asks=lv((0.53, 1e9)), **kw
        )
        assert (new.side, new.shares, new.dollars, new.skipped_reason is None) == (
            old.side,
            old.shares,
            old.dollars,
            old.skipped_reason is None,
        )
        assert new.fraction == pytest.approx(
            old.fraction
        ) and new.adjusted_fraction == pytest.approx(old.adjusted_fraction)
        assert new.executable_edge == pytest.approx(old.executable_edge)

    def test_prices_on_the_clob_not_the_gamma_quote(self) -> None:
        # The smoke-run case: Gamma said 35¢, the CLOB asked 44¢.
        k = size(
            model_prob=0.55,
            yes_asks=lv((0.44, 2000), (0.45, 5000)),
            gamma_asks=(0.35, None),
            multiplier=0.5,
            max_position_pct=0.1,
        )
        assert k.pricing_source == "clob" and k.best_ask == 0.44 and k.gamma_ask == 0.35
        assert k.entry_price is not None and k.entry_price >= 0.44
        assert k.executable_edge == pytest.approx(0.55 - k.entry_price)
        # Half-Kelly at 44¢ (it binds before the 10% cap); at 35¢ it would be far larger.
        assert k.shares == pytest.approx(0.5 * 1000 * (0.11 / 0.56) / 0.44, abs=0.01)

    def test_yes_buy_uses_yes_asks_and_no_buy_uses_no_asks(self) -> None:
        # NO asks that do not mirror the YES book: the NO book is what fills.
        yes = size(model_prob=0.7, yes_asks=lv((0.5, 1e6)), no_asks=lv((0.2, 1e6)))
        assert yes.side == "yes" and yes.entry_price == pytest.approx(0.5)
        no = size(model_prob=0.3, yes_asks=lv((0.5, 1e6)), no_asks=lv((0.55, 1e6)))
        assert (
            no.side == "no"
            and no.entry_price == pytest.approx(0.55)
            and no.best_ask == 0.55
        )

    def test_small_best_ask_uses_the_vwap(self) -> None:
        k = size()
        assert k.shares > 10 and k.entry_price is not None and k.entry_price > k.best_ask  # type: ignore[operator]
        assert (
            k.limit_price is not None
            and k.limit_price > k.entry_price
            and k.levels_used > 1
        )
        assert k.dollars == pytest.approx(
            walk_buy(LADDER, k.shares).gross_cost, abs=0.01
        )
        assert k.conservative_edge is None  # no range given

    def test_thin_book_caps_the_size(self) -> None:
        k = size(yes_asks=lv((0.44, 10), (0.45, 5)))
        assert k.depth_limited and k.shares == 15

    def test_no_share_bought_below_the_minimum_edge(self) -> None:
        # 0.6 − 0.56 = 4pp < 5pp: the 56¢ level is never bought, whatever Kelly says.
        k = size(yes_asks=lv((0.44, 10), (0.56, 1e6)))
        assert k.shares == 10 and k.limit_price == 0.44

    def test_clob_edge_below_threshold_means_no_trade(self) -> None:
        # Gamma (35¢) would show a 20pp edge; the CLOB best ask (57¢) leaves 3pp.
        k = size(
            yes_asks=lv((0.57, 1e6)), no_asks=lv((0.5, 1e6)), gamma_asks=(0.35, 0.66)
        )
        assert k.shares == 0 and "best ask" in (k.skipped_reason or "")

    def test_empty_books(self) -> None:
        k = size(yes_asks=[], no_asks=None)
        assert k.shares == 0 and k.skipped_reason == "No asks on either CLOB book"


@pytest.fixture
def home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("PM_BOT_HOME", str(tmp_path))
    return tmp_path


@pytest.fixture
def prov(monkeypatch: pytest.MonkeyPatch) -> Prov:
    import pmbot.research as research

    p = Prov(output(probability_yes=0.62, probability_low=0.55, probability_high=0.68))
    monkeypatch.setattr(research, "create_research_provider", lambda model=None: p)
    return p


def books(yes: list[BookLevel], no: list[BookLevel]) -> Any:
    return lambda a: ob(a, yes if a == "yes-asset" else no)


class TestAnalyze:
    def test_sizes_on_the_book_and_records_both_prices(
        self, home: Path, prov: Prov
    ) -> None:
        db = create_db(":memory:")
        # Gamma says 35¢/36¢; the CLOB asks 44¢ and up.
        m = make_market(best_bid=0.35, best_ask=0.36, last_trade_price=0.355)
        d = analyze(
            db,
            market=m,
            book_fetcher=books(lv((0.44, 50), (0.45, 5000)), lv((0.57, 5000))),
        )
        k = d.kelly
        assert k is not None and k.pricing_source == "clob" and k.shares > 0
        assert (
            k.best_ask == 0.44
            and k.gamma_ask == 0.36
            and k.entry_price is not None
            and k.entry_price > 0.44
        )
        assert any("Gamma quote and CLOB book disagree" in w for w in d.warnings)
        kelly = store.events(db, store.DECISION)[0]["payload"]["kelly"]
        assert (
            kelly["pricing_source"] == "clob"
            and kelly["gamma_ask"] == 0.36
            and kelly["best_ask"] == 0.44
        )
        assert (
            kelly["gamma_clob_gap"] == pytest.approx(0.08)
            and kelly["execution_vwap"] == k.entry_price
        )
        assert kelly["limit_price"] == 0.45

    def test_book_fetch_error_never_falls_back_to_gamma(
        self, home: Path, prov: Prov
    ) -> None:
        def broken(asset: str) -> PmOrderBook:
            raise TimeoutError("clob timed out")

        d = analyze(create_db(":memory:"), book_fetcher=broken)
        k = d.kelly
        assert k is not None and k.shares == 0 and k.dollars == 0
        assert k.pricing_source == "gamma"
        assert "No CLOB sizing" in (
            k.skipped_reason or ""
        ) and "informational only" in (k.skipped_reason or "")
        assert d.risk_gate is not None and not d.risk_gate.passed

    def test_one_missing_book_refuses_sizing(self, home: Path, prov: Prov) -> None:
        def half(asset: str) -> PmOrderBook:
            if asset == "no-asset":
                raise ConnectionError("down")
            return ob(asset, lv((0.5, 1e6)))

        k = analyze(create_db(":memory:"), book_fetcher=half).kelly
        assert (
            k is not None
            and k.shares == 0
            and "NO book unavailable" in (k.skipped_reason or "")
        )

    def test_stale_book_is_not_used(
        self, home: Path, prov: Prov, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        import pmbot.trading.ai_policy as sizing_mod

        set_bot_setting("risk.max_book_age_seconds", 30)
        real_now = sizing_mod.now_sec
        monkeypatch.setattr(sizing_mod, "now_sec", lambda: real_now() + 120)
        k = analyze(
            create_db(":memory:"), book_fetcher=books(lv((0.5, 1e6)), lv((0.5, 1e6)))
        ).kelly
        assert k is not None and k.shares == 0 and "old" in (k.skipped_reason or "")

    def test_offer_limit_is_the_marginal_price(self, home: Path, prov: Prov) -> None:
        d = analyze(
            create_db(":memory:"),
            book_fetcher=books(lv((0.5, 20), (0.52, 1e6)), lv((0.6, 1e6))),
        )
        k = d.kelly
        assert k is not None and k.levels_used == 2
        assert (
            k.limit_price == 0.52 and k.entry_price is not None and k.entry_price < 0.52
        )
