"""Runs before any test module imports pmbot, so no test touches ~/.polymarket-bot."""

from __future__ import annotations

import json
import os
import shutil
import tempfile

os.environ["PM_BOT_HOME"] = tempfile.mkdtemp(prefix="pmbot-test-")
os.environ["PM_BOT_PAPER"] = "true"
os.environ.pop("POLYMARKET_PRIVATE_KEY", None)
os.environ.pop("PM_BOT_MODEL", None)

from datetime import UTC, datetime, timedelta  # noqa: E402
from pathlib import Path  # noqa: E402
from typing import Any  # noqa: E402

import pytest  # noqa: E402

from pmbot.polymarket.types import NO_FEES, PmMarket, PmOutcome  # noqa: E402
from pmbot.utils.bot_config import reset_bot_config_cache  # noqa: E402

# The last market made under each id: what a fresh read of it returns by default.
MADE: dict[str, PmMarket] = {}


def make_market(**over: Any) -> PmMarket:
    base: dict[str, Any] = {
        "id": "501",
        "slug": "will-x-happen",
        "condition_id": "0x" + "ab" * 32,
        "question": "Will X happen?",
        "description": "Resolves YES if X happens.",
        "category": "Politics",
        "tags": ["Politics"],
        "event_id": "77",
        "event_slug": "x-event",
        "event_title": "X event",
        "group_item_title": None,
        "end_date": (datetime.now(UTC) + timedelta(days=30)).isoformat(),
        "active": True,
        "closed": False,
        "accepting_orders": True,
        "neg_risk": False,
        "protocol_version": 2,
        "yes": PmOutcome("Yes", "yes-asset", 0.5),
        "no": PmOutcome("No", "no-asset", 0.5),
        "best_bid": 0.49,
        "best_ask": 0.51,
        "last_trade_price": 0.5,
        "spread": 0.02,
        "one_day_price_change": 0.0,
        "volume": 1_000_000.0,
        "volume_24h": 60_000.0,
        "liquidity": 100_000.0,
        "tick_size": 0.01,
        "min_order_size": 5.0,
        "resolution_source": None,
        # A known zero fee: tests that need an unknown schedule pass fee=None.
        "fee": NO_FEES,
        "asks_crypto_price": False,
    }
    base.update(over)
    m = PmMarket(**base)
    MADE[m.id] = m
    return m


def serve_fresh(*ms: PmMarket) -> None:
    """Fresh reads of these markets return them as they are here."""
    MADE.update({m.id: m for m in ms})


@pytest.fixture(autouse=True)
def _fresh_settings() -> Any:
    """Every test starts from default settings (and a readable config.json)."""
    from pmbot.utils.paths import app_path

    app_path("KILL").unlink(missing_ok=True)
    from pmbot.utils.bot_config import DEFAULT_SETTINGS

    # No order-book snapshot files unless a test asks for them.
    app_path("config.json").write_text(
        json.dumps({**DEFAULT_SETTINGS, "history.book_levels": 0})
    )
    reset_bot_config_cache()
    yield
    reset_bot_config_cache()


@pytest.fixture(autouse=True)
def _no_network_markets(monkeypatch: pytest.MonkeyPatch) -> Any:
    """A market read again before money (polymarket/fresh.py) is the one the test
    made last under that id. `serve_fresh` or a fake fetcher moves it."""
    from pmbot.polymarket import fresh
    from pmbot.polymarket.public import MarketFetch

    def fetch(ids: list[str]) -> MarketFetch:
        found = {i: MADE[i] for i in ids if i in MADE}
        return MarketFetch(found, [i for i in ids if i not in found])

    monkeypatch.setattr(fresh, "fetcher", fetch)
    yield
    MADE.clear()


def fees_agree(m: PmMarket) -> Any:
    from pmbot.polymarket.clob_fees import FeeCheck

    if m.fee is None:
        return FeeCheck("gamma_unknown", None, None, "fee schedule unknown on Gamma")
    return FeeCheck("match", m.fee, m.fee, None)


def move_home(monkeypatch: pytest.MonkeyPatch, folder: Path) -> None:
    """Give the test a home folder of its own, with its settings so far."""
    from pmbot.utils.paths import app_path

    shutil.copy(app_path("config.json"), folder / "config.json")
    monkeypatch.setenv("PM_BOT_HOME", str(folder))


def flat_book(m: PmMarket, asset_id: str) -> Any:
    """A deep one-level book at the market's Gamma quote: YES asks at best_ask,
    NO asks at 1 − best_bid. On it, CLOB sizing equals the old Gamma formula."""
    from pmbot.polymarket.types import BookLevel, PmOrderBook

    yes = asset_id == m.yes.asset_id
    ask = m.best_ask if yes else (1 - m.best_bid if m.best_bid is not None else None)
    bid = m.best_bid if yes else (1 - m.best_ask if m.best_ask is not None else None)
    asks = [BookLevel(round(ask, 4), 1e7)] if ask is not None and 0 < ask < 1 else []
    bids = [BookLevel(round(bid, 4), 1e7)] if bid is not None and 0 < bid < 1 else []
    return PmOrderBook(
        asset_id,
        bids,
        asks,
        bids[0].price if bids else None,
        asks[0].price if asks else None,
        None,
        None,
        None,
    )


@pytest.fixture(autouse=True)
def _offline_exchange(monkeypatch: pytest.MonkeyPatch) -> None:
    """No test reaches the real exchange: reading an order back fails unless a
    test installs its own fake reconcile.live_api."""
    import pmbot.trading.reconcile as reconcile_mod

    class Offline:
        def __getattr__(self, name: str) -> Any:
            def fail(*a: Any, **k: Any) -> Any:
                raise ConnectionError("offline test exchange")

            return fail

    monkeypatch.setattr(reconcile_mod, "live_api", Offline())


@pytest.fixture(autouse=True)
def _exchange_clock_agrees(monkeypatch: pytest.MonkeyPatch) -> None:
    """The runtime compares its clock with the exchange's: no test asks it."""
    import time

    import pmbot.autonomy.fill_check as fill_check
    import pmbot.ops.clock as clock
    import pmbot.utils.network as network

    monkeypatch.setattr(clock, "exchange_time", time.time)
    monkeypatch.setattr(network, "sleep", lambda _: None)
    monkeypatch.setattr(fill_check, "sleep", lambda _: None)
    for name in ("HEARTBEAT_URL", "TELEGRAM_TOKEN", "TELEGRAM_CHAT"):
        monkeypatch.delenv(f"PM_BOT_{name}", raising=False)


@pytest.fixture(autouse=True)
def _clob_fees_agree(monkeypatch: pytest.MonkeyPatch) -> None:
    """The CLOB fee-schedule check reads the exchange: by default it agrees with
    the market's Gamma schedule. tests/test_net_kelly.py tests the real check."""
    import pmbot.trading.ai_policy as ai_policy

    monkeypatch.setattr(ai_policy, "check_fee_schedule", fees_agree)


@pytest.fixture(autouse=True)
def _no_network_books(monkeypatch: pytest.MonkeyPatch) -> None:
    """analyze prices on CLOB books. Unless a test passes its own book_fetcher,
    serve flat_book() instead of calling the network."""
    import pmbot.commands.analyze as analyze_mod

    real = analyze_mod.fetch_books

    def fake(m: PmMarket, fetcher: Any, **kw: Any) -> Any:
        if fetcher is analyze_mod.fetch_order_book:
            fetcher = lambda asset: flat_book(m, asset)  # noqa: E731
        return real(m, fetcher, **kw)

    monkeypatch.setattr(analyze_mod, "fetch_books", fake)


def fresh_live_snapshot(db: Any, **over: Any) -> None:
    """A just-taken live risk snapshot with no losses, so a live BUY in a test is
    judged on current account state without a wallet or network."""
    from pmbot.db import now_sec
    from pmbot.db.repo import insert_risk_snapshot

    snap: dict[str, Any] = {
        "timestamp": now_sec(),
        "cash_balance": 1000.0,
        "portfolio_value": 1000.0,
        "open_exposure": 0.0,
        "available_bankroll": 1000.0,
        "daily_pnl": 0.0,
        "drawdown_current": 0.0,
        "drawdown_max": 0.0,
        "positions_count": 0,
        "circuit_breaker_on": 0,
        "mode": "live",
    }
    snap.update(over)
    insert_risk_snapshot(db, snap)


@pytest.fixture
def live_account(monkeypatch: pytest.MonkeyPatch) -> Any:
    """Stand in for the live account in execute_order(): a fresh live snapshot
    with $1000 cash, an empty wallet, and a ledger reconciled just now."""
    import pmbot.risk.exposure as exposure_mod
    import pmbot.trading.orders as orders_mod
    import pmbot.trading.reconcile as reconcile_mod
    from pmbot.trading.bankroll import Bankroll, get_bankroll

    def refresh(db: Any, paper: bool) -> Any:
        if paper:
            return get_bankroll(db, True)
        fresh_live_snapshot(db)
        return Bankroll(1000.0, "live")

    monkeypatch.setattr(exposure_mod, "live_sources", lambda: ([], []))
    monkeypatch.setattr(orders_mod, "refresh_risk_snapshot", refresh)
    monkeypatch.setattr(reconcile_mod, "live_buy_block_reason", lambda db, asset: None)
    from pmbot.polymarket import access, allowance

    monkeypatch.setattr(access, "trading_problem", lambda: None)
    monkeypatch.setattr(allowance, "buy_problem", lambda *_: None)


@pytest.fixture
def stub_book() -> Any:
    """Serve one order book (these bids/asks) for every token from the public client."""
    from types import SimpleNamespace as NS

    from pmbot.polymarket.public import set_public_client_for_tests

    def install(bids: list[tuple[str, str]], asks: list[tuple[str, str]]) -> None:
        book = NS(
            asset_id="yes-asset",
            timestamp=None,
            bids=[NS(price=p, size=s) for p, s in bids],
            asks=[NS(price=p, size=s) for p, s in asks],
        )
        set_public_client_for_tests(NS(get_order_book=lambda **_: book))

    yield install
    set_public_client_for_tests(None)
