"""Schema v13 and its migration (docs/roadmap/v0.11.1-paper-correctness.md §9)."""

from __future__ import annotations

import json
import signal
import sqlite3
import stat
import subprocess
import sys
import textwrap
from pathlib import Path
from typing import Any

import pytest

from pmbot.db import create_db
from pmbot.db import schema as schema_mod
from pmbot.db.schema import SCHEMA_VERSION, MigrationError

T0 = 1_790_000_000


def make_v12(path: Path) -> sqlite3.Connection:
    """A database as 0.11.0 left it."""
    d = sqlite3.connect(path, isolation_level=None)
    d.row_factory = sqlite3.Row
    d.execute("PRAGMA journal_mode = WAL")
    schema_mod.build_v12(d)
    d.execute("INSERT OR REPLACE INTO meta VALUES ('schema_version', '12')")
    return d


def position(
    d: sqlite3.Connection, market: str = "m", side: str = "yes", **over: Any
) -> int:
    row: dict[str, Any] = {
        "market_id": market,
        "asset_id": f"{market}-{side}",
        "side": side,
        "shares": 100.0,
        "avg_price": 0.52,
        "paper": 1,
        "status": "settled",
        "opened_at": T0,
        "closed_at": T0 + 1000,
        "settled_outcome": 1,
        "realized_pnl": 48.0,
        **over,
    }
    cur = d.execute(
        f"INSERT INTO positions ({', '.join(row)}) VALUES ({', '.join('?' * len(row))})",
        tuple(row.values()),
    )
    return int(cur.lastrowid or 0)


def order_fill(
    d: sqlite3.Connection,
    n: int,
    *,
    at: int,
    market: str = "m",
    side: str = "yes",
    action: str = "buy",
) -> None:
    d.execute(
        "INSERT INTO orders (id, intent_id, market_id, asset_id, side, action, order_type,"
        " requested_shares, bound, filled_shares, status, mode, source, created_at, updated_at)"
        " VALUES (?, ?, ?, 'a', ?, ?, 'market', 100, 0.52, 100, 'filled', 'paper', 'cli', ?, ?)",
        (n, f"i{n}", market, side, action, at, at),
    )
    d.execute(
        "INSERT INTO fills (fill_id, order_ref, shares, price, price_source, mode, timestamp)"
        " VALUES (?, ?, 100, 0.52, 'paper_book', 'paper', ?)",
        (f"f{n}", n, at),
    )


def resolution(d: sqlite3.Connection, market: str, payload: dict[str, Any]) -> None:
    d.execute(
        "INSERT INTO audit_log (timestamp, type, market_id, payload) VALUES (?, 'RESOLUTION', ?, ?)",
        (T0, market, json.dumps(payload)),
    )


def version(d: sqlite3.Connection) -> str:
    return str(
        d.execute("SELECT value FROM meta WHERE key = 'schema_version'").fetchone()[0]
    )


def shape(d: sqlite3.Connection) -> dict[str, Any]:
    tables = [
        r[0]
        for r in d.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table' AND name NOT LIKE 'sqlite_%'"
        )
    ]
    out: dict[str, Any] = {
        t: [tuple(c) for c in d.execute(f"PRAGMA table_info({t})")] for t in tables
    }
    out["indexes"] = sorted(
        (r[0], r[1])
        for r in d.execute(
            "SELECT name, sql FROM sqlite_master WHERE type = 'index' AND sql NOT NULL"
        )
    )
    return out


NEW_COLUMNS = {
    "fills": {"position_id"},
    "research_reports": {
        "quote_at",
        "market_prob_after",
        "quote_after_at",
        "purpose",
        "event_id",
        "raw_answer",
        "served_model",
    },
    "autonomy_decisions": {"retryable", "decision_event_id"},
    "risk_snapshots": {"valuation", "fee_incomplete"},
    "orders": {"report_id"},
    "settlements": {
        "position_id",
        "market_id",
        "payout_yes",
        "verification",
        "resolution_status",
        "uma_resolution_status",
        "closed_time",
        "first_seen_at",
        "settled_at",
        "shares",
        "pnl",
        "source",
    },
    "resolution_observations": {
        "market_id",
        "reading",
        "first_seen_at",
        "last_seen_at",
        "seen_count",
        "yes_price",
        "no_price",
        "alerted_at",
    },
    "position_marks": {"position_id", "marked_at", "value"},
    "research_evidence": {
        "report_id",
        "rank",
        "url",
        "title",
        "query",
        "published_at",
        "retrieved_at",
        "snippet",
        "content_hash",
        "cited",
    },
}


def test_v13_has_everything_the_three_releases_need() -> None:
    d = create_db(":memory:")
    assert SCHEMA_VERSION == 13 and version(d) == "13"
    for table, cols in NEW_COLUMNS.items():
        have = {r[1] for r in d.execute(f"PRAGMA table_info({table})")}
        assert cols <= have, (table, cols - have)


def test_a_migrated_database_has_the_schema_of_a_fresh_one(tmp_path: Path) -> None:
    make_v12(tmp_path / "old.db").close()
    assert shape(create_db(str(tmp_path / "old.db"))) == shape(
        create_db(str(tmp_path / "new.db"))
    )


def test_retryable_decisions_do_not_use_up_a_report() -> None:
    d = create_db(":memory:")
    sql = (
        "INSERT INTO autonomy_decisions (created_at, kind, market_id, report_id, status, retryable)"
        " VALUES (1, 'entry', 'm', 7, 'rejected', ?)"
    )
    d.execute(sql, (1,))
    d.execute(sql, (1,))
    d.execute(sql, (None,))
    with pytest.raises(sqlite3.IntegrityError):
        d.execute(sql, (0,))


class TestBackup:
    def test_a_database_with_data_is_backed_up_first(self, tmp_path: Path) -> None:
        old = make_v12(tmp_path / "bot.db")
        position(old)  # still only in the WAL: the connection stays open
        d = create_db(str(tmp_path / "bot.db"))
        [copy] = (tmp_path / "backups").glob("*.db")
        assert stat.S_IMODE(copy.stat().st_mode) == 0o600
        b = sqlite3.connect(copy)
        assert b.execute("SELECT COUNT(*) FROM positions").fetchone()[0] == 1
        assert version(b) == "12" and version(d) == "13"

    def test_no_backup_for_a_new_or_empty_or_current_database(
        self, tmp_path: Path
    ) -> None:
        create_db(str(tmp_path / "new.db")).close()
        make_v12(tmp_path / "empty.db").close()
        create_db(str(tmp_path / "empty.db")).close()
        create_db(str(tmp_path / "empty.db")).close()
        assert not (tmp_path / "backups").exists()

    def test_a_backup_that_does_not_match_stops_the_migration(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        old = make_v12(tmp_path / "bot.db")
        position(old)
        monkeypatch.setattr(
            schema_mod, "copy_database", lambda src, dest: make_v12(Path(dest)).close()
        )
        with pytest.raises(MigrationError, match="backup"):
            create_db(str(tmp_path / "bot.db"))
        assert version(old) == "12"
        assert not old.execute(
            "SELECT 1 FROM sqlite_master WHERE name = 'settlements'"
        ).fetchone()
        assert not list((tmp_path / "backups").glob("*.db"))


def test_a_newer_database_is_refused_and_left_alone(tmp_path: Path) -> None:
    d = create_db(str(tmp_path / "bot.db"))
    d.execute("UPDATE meta SET value = '14' WHERE key = 'schema_version'")
    with pytest.raises(MigrationError, match="newer"):
        create_db(str(tmp_path / "bot.db"))
    assert version(d) == "14"


def _py(code: str) -> subprocess.Popen[bytes]:
    return subprocess.Popen(
        [sys.executable, "-c", textwrap.dedent(code)],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )


def test_six_starts_at_once_migrate_once(tmp_path: Path) -> None:
    old = make_v12(tmp_path / "bot.db")
    position(old)
    procs = [
        _py(f"from pmbot.db import create_db; create_db({str(tmp_path / 'bot.db')!r})")
        for _ in range(6)
    ]
    for p in procs:
        assert p.wait(timeout=60) == 0, p.stderr.read().decode()  # type: ignore[union-attr]
    d = create_db(str(tmp_path / "bot.db"))
    assert version(d) == "13"
    assert d.execute("SELECT COUNT(*) FROM settlements").fetchone()[0] == 1
    assert len(list((tmp_path / "backups").glob("*.db"))) == 1


def test_kill_9_during_the_migration_leaves_v12(tmp_path: Path) -> None:
    old = make_v12(tmp_path / "bot.db")
    position(old)
    before = shape(old)
    p = _py(
        f"""
        import os, signal
        from pmbot.db import create_db, schema
        schema._link_legacy = lambda db: os.kill(os.getpid(), signal.SIGKILL)
        create_db({str(tmp_path / "bot.db")!r})
    """
    )
    assert p.wait(timeout=60) == -signal.SIGKILL
    assert version(old) == "12" and shape(old) == before
    old.close()
    assert version(create_db(str(tmp_path / "bot.db"))) == "13"


class TestLegacySettlements:
    def migrate(self, tmp_path: Path, d: sqlite3.Connection) -> sqlite3.Connection:
        d.close()
        return create_db(str(tmp_path / "bot.db"))

    @pytest.mark.parametrize(
        ("side", "outcome", "payout_yes"),
        [
            ("yes", 1, 1.0),
            ("yes", 0, 0.0),
            ("no", 1, 0.0),
            ("no", 0, 1.0),
            ("yes", 0.5, 0.5),
            ("no", 0.5, 0.5),
        ],
    )
    def test_payout_is_for_yes_and_outcome_for_the_held_side(
        self, tmp_path: Path, side: str, outcome: float, payout_yes: float
    ) -> None:
        old = make_v12(tmp_path / "bot.db")
        pid = position(old, side=side, settled_outcome=outcome, realized_pnl=12.5)
        d = self.migrate(tmp_path, old)
        [s] = d.execute("SELECT * FROM settlements").fetchall()
        assert (s["position_id"], s["payout_yes"], s["source"]) == (
            pid,
            payout_yes,
            "legacy",
        )
        assert (s["pnl"], s["shares"], s["settled_at"]) == (12.5, 100, T0 + 1000)
        assert (
            d.execute("SELECT settled_outcome FROM positions").fetchone()[0] == outcome
        )

    @pytest.mark.parametrize("outcome", [None, 0.7])
    def test_an_ambiguous_outcome_gets_no_row(
        self, tmp_path: Path, outcome: Any
    ) -> None:
        old = make_v12(tmp_path / "bot.db")
        pid = position(old, settled_outcome=outcome)
        d = self.migrate(tmp_path, old)
        assert not d.execute("SELECT 1 FROM settlements").fetchone()
        assert schema_mod.legacy_unmapped(d) == {pid}

    def test_a_resolution_that_disagrees_gets_no_row(self, tmp_path: Path) -> None:
        old = make_v12(tmp_path / "bot.db")
        bad = position(old, "a")
        good = position(old, "b", side="no", settled_outcome=0)
        resolution(old, "a", {"yes_won": False})
        resolution(old, "b", {"yes_won": True})
        d = self.migrate(tmp_path, old)
        assert [r[0] for r in d.execute("SELECT position_id FROM settlements")] == [
            good
        ]
        assert schema_mod.legacy_unmapped(d) == {bad}

    def test_open_and_closed_positions_get_no_row(self, tmp_path: Path) -> None:
        old = make_v12(tmp_path / "bot.db")
        position(old, status="open", settled_outcome=None)
        position(old, status="closed", settled_outcome=None)
        d = self.migrate(tmp_path, old)
        assert not d.execute("SELECT 1 FROM settlements").fetchone()
        assert schema_mod.legacy_unmapped(d) == set()

    def test_a_downgrade_and_upgrade_maps_only_what_is_new(
        self, tmp_path: Path
    ) -> None:
        """0.11.0 restamps the database as v12. Coming back must not repeat work."""
        old = make_v12(tmp_path / "bot.db")
        position(old, "a")
        d = self.migrate(tmp_path, old)
        position(d, "b")
        d.execute("UPDATE meta SET value = '12' WHERE key = 'schema_version'")
        d = self.migrate(tmp_path, d)
        assert d.execute("SELECT COUNT(*) FROM settlements").fetchone()[0] == 2


class TestLegacyFills:
    def test_a_fill_is_linked_when_exactly_one_position_matches(
        self, tmp_path: Path
    ) -> None:
        old = make_v12(tmp_path / "bot.db")
        first = position(old, opened_at=T0, closed_at=T0 + 100, status="closed")
        second = position(old, opened_at=T0 + 500, closed_at=None, status="open")
        order_fill(old, 1, at=T0)
        order_fill(old, 2, at=T0 + 100, action="sell")
        order_fill(old, 3, at=T0 + 499)  # the clock ticked before the position row
        order_fill(old, 4, at=T0 + 300)  # belongs to neither
        old.close()
        d = create_db(str(tmp_path / "bot.db"))
        got = {r[0]: r[1] for r in d.execute("SELECT fill_id, position_id FROM fills")}
        assert got == {"f1": first, "f2": first, "f3": second, "f4": None}

    def test_two_matches_link_nothing(self, tmp_path: Path) -> None:
        old = make_v12(tmp_path / "bot.db")
        position(old, opened_at=T0, closed_at=T0 + 100, status="closed")
        position(old, opened_at=T0 + 100, closed_at=None, status="open")
        order_fill(old, 1, at=T0 + 100)
        old.close()
        d = create_db(str(tmp_path / "bot.db"))
        assert d.execute("SELECT position_id FROM fills").fetchone()[0] is None


def test_new_fills_name_their_position(stub_book: Any) -> None:
    from pmbot.trading.orders import execute_order
    from test_paper_depth import req

    stub_book([("0.48", "1000")], [("0.52", "1000")])
    d = create_db(":memory:")
    execute_order(d, req(shares=20))
    execute_order(d, req(shares=20, action="sell"))
    pid = d.execute("SELECT id FROM positions").fetchone()[0]
    assert [r[0] for r in d.execute("SELECT position_id FROM fills")] == [pid, pid]
