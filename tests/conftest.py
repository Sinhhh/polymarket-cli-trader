"""Runs before any test module imports pmbot, so no test touches ~/.polymarket-bot."""

from __future__ import annotations

import os
import tempfile

os.environ["PM_BOT_HOME"] = tempfile.mkdtemp(prefix="pmbot-test-")
os.environ["PM_BOT_PAPER"] = "true"
os.environ.pop("POLYMARKET_PRIVATE_KEY", None)
os.environ.pop("PM_BOT_MODEL", None)

from datetime import UTC, datetime, timedelta  # noqa: E402
from typing import Any  # noqa: E402

import pytest  # noqa: E402

from pmbot.polymarket.types import PmMarket, PmOutcome  # noqa: E402
from pmbot.utils.bot_config import reset_bot_config_cache, set_bot_setting  # noqa: E402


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
    }
    base.update(over)
    return PmMarket(**base)


@pytest.fixture(autouse=True)
def _fresh_settings() -> Any:
    """Every test starts from default settings."""
    reset_bot_config_cache()
    from pmbot.utils.bot_config import DEFAULT_SETTINGS

    for k, v in DEFAULT_SETTINGS.items():
        set_bot_setting(k, v)
    # No order-book snapshots unless a test asks for them: analyze would otherwise
    # fetch real books over the network.
    set_bot_setting("history.book_levels", 0)
    yield
    reset_bot_config_cache()
