from __future__ import annotations

import sqlite3
import time
from datetime import UTC, datetime

from ..utils.paths import app_path, ensure_app_home
from .schema import migrate

_db: sqlite3.Connection | None = None


def create_db(path: str) -> sqlite3.Connection:
    """Create a database at `path` (use ':memory:' in tests) and run migrations.

    Autocommit mode: every helper in repo.py is a single statement. What needs
    several uses trading.ledger.atomic().
    """
    d = sqlite3.connect(path, isolation_level=None, check_same_thread=False)
    d.row_factory = sqlite3.Row
    d.execute("PRAGMA busy_timeout = 5000")
    d.execute("PRAGMA journal_mode = WAL")
    d.execute("PRAGMA foreign_keys = ON")
    try:
        migrate(d)
    except BaseException:
        d.close()
        raise
    return d


def get_db() -> sqlite3.Connection:
    """Process-wide database at ~/.polymarket-bot/polymarket-bot.db."""
    global _db
    if _db is None:
        ensure_app_home()
        _db = create_db(str(app_path("polymarket-bot.db")))
    return _db


def set_db_for_tests(d: sqlite3.Connection | None) -> None:
    global _db
    _db = d


def now_sec() -> int:
    return int(time.time())


def start_of_utc_day(t: float | None = None) -> int:
    d = datetime.fromtimestamp(time.time() if t is None else t, UTC)
    return int(datetime(d.year, d.month, d.day, tzinfo=UTC).timestamp())
