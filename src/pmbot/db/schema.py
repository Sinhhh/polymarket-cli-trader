"""Idempotent migrations. Bump SCHEMA_VERSION and append a step to add more.
Same schema as the TypeScript version, so an existing polymarket-bot.db keeps working.

All of them run in one transaction, after a checked backup when the database has
data: a crash or an error leaves the old database as it was. A database newer
than this code is refused, never restamped.
"""

from __future__ import annotations

import json
import os
import secrets
import sqlite3
import time
from pathlib import Path
from typing import Any

SCHEMA_VERSION = 13
# Compared between the database and its backup, and what "has data" means.
_COUNTED = ("orders", "fills", "positions", "trades", "research_reports", "audit_log")
# A position row could be stamped a moment after the fill that opened it.
_LINK_SLACK_SECONDS = 2
_LEGACY_UNMAPPED = "legacy_unmapped"


class MigrationError(Exception):
    """The database was not migrated and was left as it was."""


_DDL = """
CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);

CREATE TABLE IF NOT EXISTS research_reports (
  id              INTEGER PRIMARY KEY AUTOINCREMENT,
  market_id       TEXT NOT NULL,
  slug            TEXT,
  question        TEXT NOT NULL,
  provider        TEXT NOT NULL,
  model           TEXT NOT NULL,
  model_prob      REAL NOT NULL,
  confidence      TEXT NOT NULL,
  evidence_grade  TEXT,
  market_prob_at  REAL,
  summary         TEXT,
  drivers_json    TEXT NOT NULL DEFAULT '[]',
  catalysts_json  TEXT NOT NULL DEFAULT '[]',
  sources_json    TEXT NOT NULL DEFAULT '[]',
  raw_json        TEXT,
  created_at      INTEGER NOT NULL,
  expires_at      INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_reports_market ON research_reports(market_id, created_at DESC);

CREATE TABLE IF NOT EXISTS edge_history (
  id            INTEGER PRIMARY KEY AUTOINCREMENT,
  market_id     TEXT NOT NULL,
  slug          TEXT,
  question      TEXT,
  category      TEXT,
  end_date      TEXT,
  timestamp     INTEGER NOT NULL,
  model_prob    REAL NOT NULL,
  market_prob   REAL NOT NULL,
  edge          REAL NOT NULL,
  confidence    TEXT NOT NULL,
  report_id     INTEGER REFERENCES research_reports(id),
  resolved_outcome INTEGER,
  resolved_at   INTEGER
);
CREATE INDEX IF NOT EXISTS idx_edge_market ON edge_history(market_id, timestamp DESC);
CREATE INDEX IF NOT EXISTS idx_edge_time ON edge_history(timestamp DESC);

CREATE TABLE IF NOT EXISTS trades (
  id            INTEGER PRIMARY KEY AUTOINCREMENT,
  timestamp     INTEGER NOT NULL,
  market_id     TEXT NOT NULL,
  slug          TEXT,
  question      TEXT,
  category      TEXT,
  asset_id      TEXT NOT NULL,
  side          TEXT NOT NULL CHECK (side IN ('yes','no')),
  action        TEXT NOT NULL CHECK (action IN ('buy','sell')),
  shares        REAL NOT NULL,
  price         REAL NOT NULL,
  notional      REAL NOT NULL,
  order_type    TEXT NOT NULL,
  order_id      TEXT,
  status        TEXT NOT NULL,
  paper         INTEGER NOT NULL DEFAULT 0,
  realized_pnl  REAL,
  model_prob    REAL,
  market_prob   REAL
);
CREATE INDEX IF NOT EXISTS idx_trades_time ON trades(timestamp DESC);

CREATE TABLE IF NOT EXISTS positions (
  id            INTEGER PRIMARY KEY AUTOINCREMENT,
  market_id     TEXT NOT NULL,
  slug          TEXT,
  question      TEXT,
  category      TEXT,
  event_id      TEXT,
  asset_id      TEXT NOT NULL,
  side          TEXT NOT NULL CHECK (side IN ('yes','no')),
  shares        REAL NOT NULL,
  avg_price     REAL NOT NULL,
  paper         INTEGER NOT NULL DEFAULT 0,
  status        TEXT NOT NULL DEFAULT 'open' CHECK (status IN ('open','closed','settled')),
  opened_at     INTEGER NOT NULL,
  closed_at     INTEGER,
  model_prob_at_entry  REAL,
  market_prob_at_entry REAL,
  settled_outcome INTEGER,
  realized_pnl  REAL
);
CREATE INDEX IF NOT EXISTS idx_positions_status ON positions(status, paper);

CREATE TABLE IF NOT EXISTS risk_snapshots (
  id                 INTEGER PRIMARY KEY AUTOINCREMENT,
  timestamp          INTEGER NOT NULL,
  cash_balance       REAL,
  portfolio_value    REAL,
  open_exposure      REAL,
  available_bankroll REAL,
  daily_pnl          REAL,
  drawdown_current   REAL,
  drawdown_max       REAL,
  positions_count    INTEGER,
  circuit_breaker_on INTEGER NOT NULL DEFAULT 0,
  mode               TEXT NOT NULL DEFAULT 'live' CHECK (mode IN ('paper','live'))
);

CREATE TABLE IF NOT EXISTS alerts (
  id         INTEGER PRIMARY KEY AUTOINCREMENT,
  timestamp  INTEGER NOT NULL,
  market_id  TEXT NOT NULL,
  slug       TEXT,
  question   TEXT,
  edge       REAL NOT NULL,
  model_prob REAL NOT NULL,
  market_prob REAL NOT NULL,
  confidence TEXT NOT NULL,
  acknowledged INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS audit_log (
  id        INTEGER PRIMARY KEY AUTOINCREMENT,
  timestamp INTEGER NOT NULL,
  type      TEXT NOT NULL,
  market_id TEXT,
  payload   TEXT NOT NULL
);
"""


def _columns(db: sqlite3.Connection, table: str) -> set[str]:
    return {r[1] for r in db.execute(f"PRAGMA table_info({table})").fetchall()}


def _add_columns(db: sqlite3.Connection, table: str, columns: dict[str, str]) -> None:
    have = _columns(db, table)
    for name, type_ in columns.items():
        if name not in have:
            db.execute(f"ALTER TABLE {table} ADD COLUMN {name} {type_}")


def _script(db: sqlite3.Connection, sql: str) -> None:
    """executescript() commits the transaction it is called in; this does not."""
    statement = ""
    for line in sql.splitlines(keepends=True):
        statement += line
        if sqlite3.complete_statement(statement):
            db.execute(statement)
            statement = ""
    assert not statement.strip(), f"incomplete statement: {statement}"


def _migrate_v2(db: sqlite3.Connection) -> None:
    """v2: risk snapshots carry their account mode. Rows written before v2 came
    only from the live bankroll path, so they default to 'live'."""
    if "mode" not in _columns(db, "risk_snapshots"):
        db.execute(
            "ALTER TABLE risk_snapshots ADD COLUMN mode TEXT NOT NULL DEFAULT 'live'"
            " CHECK (mode IN ('paper','live'))"
        )
    db.execute(
        "CREATE INDEX IF NOT EXISTS idx_snapshots_mode ON risk_snapshots(mode, timestamp DESC)"
    )


_DDL_V3 = """
-- One row per order pmbot submits (or tries to): the intent, its exchange id
-- once known, and where it is in its lifecycle. An order is not a fill.
CREATE TABLE IF NOT EXISTS orders (
  id                INTEGER PRIMARY KEY AUTOINCREMENT,
  intent_id         TEXT NOT NULL UNIQUE,
  exchange_order_id TEXT UNIQUE,
  market_id         TEXT NOT NULL,
  slug              TEXT,
  question          TEXT,
  category          TEXT,
  event_id          TEXT,
  asset_id          TEXT NOT NULL,
  side              TEXT NOT NULL CHECK (side IN ('yes','no')),
  action            TEXT NOT NULL CHECK (action IN ('buy','sell')),
  order_type        TEXT NOT NULL,
  requested_shares  REAL NOT NULL,
  limit_price       REAL,
  bound             REAL NOT NULL,
  filled_shares     REAL NOT NULL DEFAULT 0,
  status            TEXT NOT NULL CHECK (status IN (
                      'submitting','open','partially_filled','filled',
                      'cancelled','rejected','expired','unknown')),
  mode              TEXT NOT NULL CHECK (mode IN ('paper','live')),
  source            TEXT NOT NULL,
  model_prob        REAL,
  market_prob       REAL,
  note              TEXT,
  created_at        INTEGER NOT NULL,
  updated_at        INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_orders_status ON orders(mode, status);
CREATE INDEX IF NOT EXISTS idx_orders_asset ON orders(asset_id, status);

-- One row per executed quantity, keyed so the same fill can never be booked twice.
CREATE TABLE IF NOT EXISTS fills (
  id           INTEGER PRIMARY KEY AUTOINCREMENT,
  fill_id      TEXT NOT NULL UNIQUE,
  order_ref    INTEGER NOT NULL REFERENCES orders(id),
  shares       REAL NOT NULL CHECK (shares > 0),
  price        REAL NOT NULL,
  fee          REAL,
  price_source TEXT NOT NULL,
  mode         TEXT NOT NULL CHECK (mode IN ('paper','live')),
  timestamp    INTEGER NOT NULL,
  trade_ref    INTEGER REFERENCES trades(id)
);
CREATE INDEX IF NOT EXISTS idx_fills_order ON fills(order_ref);
"""


def _migrate_v3(db: sqlite3.Connection) -> None:
    """v3: orders and fills tables; positions record where they came from
    ('pmbot' fills, or 'wallet' when imported from a live wallet by `sync`)."""
    _script(db, _DDL_V3)
    if "origin" not in _columns(db, "positions"):
        db.execute(
            "ALTER TABLE positions ADD COLUMN origin TEXT NOT NULL DEFAULT 'pmbot'"
        )


def _migrate_v4(db: sqlite3.Connection) -> None:
    """v4: trading fees (docs/architecture/fees.md). Each fill and trade carries
    its fee and where it came from ('actual' / 'estimated' / 'unknown'); orders
    keep the market's fee schedule at order time; positions accumulate the fees
    of their fills. Rows from before v4 are 'unknown', never repriced."""
    fills = _columns(db, "fills")
    if "fee_source" not in fills:
        db.execute(
            "ALTER TABLE fills ADD COLUMN fee_source TEXT NOT NULL DEFAULT 'unknown'"
        )
    if "fee_detail" not in fills:
        db.execute("ALTER TABLE fills ADD COLUMN fee_detail TEXT")
    trades = _columns(db, "trades")
    if "fee" not in trades:
        db.execute("ALTER TABLE trades ADD COLUMN fee REAL")
    if "fee_source" not in trades:
        db.execute(
            "ALTER TABLE trades ADD COLUMN fee_source TEXT NOT NULL DEFAULT 'unknown'"
        )
    if "fee_schedule" not in _columns(db, "orders"):
        db.execute("ALTER TABLE orders ADD COLUMN fee_schedule TEXT")
    positions = _columns(db, "positions")
    if "fees" not in positions:
        db.execute("ALTER TABLE positions ADD COLUMN fees REAL NOT NULL DEFAULT 0")
    if "fees_unknown" not in positions:
        db.execute(
            "ALTER TABLE positions ADD COLUMN fees_unknown INTEGER NOT NULL DEFAULT 0"
        )
        # Every position that exists now was filled before fees were recorded.
        db.execute("UPDATE positions SET fees_unknown = 1")


def _migrate_v5(db: sqlite3.Connection) -> None:
    """v5: execution quality. Each order keeps the pre-trade estimate made from
    the book it was checked against (JSON: touch, mid, estimated immediate fill,
    VWAP and fee), so its fills can later be measured against it. Orders from
    before v5 have none and are reported as such, never re-estimated."""
    if "pretrade" not in _columns(db, "orders"):
        db.execute("ALTER TABLE orders ADD COLUMN pretrade TEXT")


def _migrate_v6(db: sqlite3.Connection) -> None:
    """v6: an alert keeps the edge left after the estimated taker fee and its
    class ('net' / 'gross_only' / 'fee_unknown'). Alerts from before v6 have
    neither and are shown as unclassified, never re-estimated."""
    cols = _columns(db, "alerts")
    if "net_edge" not in cols:
        db.execute("ALTER TABLE alerts ADD COLUMN net_edge REAL")
    if "fee_class" not in cols:
        db.execute("ALTER TABLE alerts ADD COLUMN fee_class TEXT")


def _migrate_v7(db: sqlite3.Connection) -> None:
    """v7: multi-role research. A report records the research.mode that made it
    (NULL = single, every report from before v7), so the cache never returns a
    report of the other mode. research_usage is the ledger of what each research
    run used, failed runs included, for the daily LLM-call and web-search caps."""
    if "research_mode" not in _columns(db, "research_reports"):
        db.execute("ALTER TABLE research_reports ADD COLUMN research_mode TEXT")
    _script(
        db,
        """
CREATE TABLE IF NOT EXISTS research_usage (
  id             INTEGER PRIMARY KEY AUTOINCREMENT,
  created_at     INTEGER NOT NULL,
  market_id      TEXT NOT NULL,
  research_mode  TEXT NOT NULL,
  report_id      INTEGER,              -- NULL when the run failed
  llm_calls      INTEGER NOT NULL,
  web_searches   INTEGER NOT NULL,
  input_tokens   INTEGER,              -- NULL when the provider did not report them
  output_tokens  INTEGER,
  charged        TEXT NOT NULL         -- 'measured'; 'partial' when a failed role was charged its worst case; 'worst_case' for a failed run; 'rejected' (0 calls) when the API refused the account
);
CREATE INDEX IF NOT EXISTS idx_research_usage_time ON research_usage(created_at);
""",
    )


def _migrate_v8(db: sqlite3.Connection) -> None:
    """v8: paired A/B research (roadmap v0.9 §8). A shadow report is the second
    report of a sampled market, made in the other research.mode: it is evaluated,
    never cached, sized or alerted on. Both reports of a pair carry ab_pair (the
    id of the active-mode report); a sampled market whose shadow failed keeps
    ab_pair on its one report, so the missing arm counts against coverage."""
    cols = _columns(db, "research_reports")
    if "shadow" not in cols:
        db.execute(
            "ALTER TABLE research_reports ADD COLUMN shadow INTEGER NOT NULL DEFAULT 0"
        )
    if "ab_pair" not in cols:
        db.execute("ALTER TABLE research_reports ADD COLUMN ab_pair INTEGER")
    db.execute(
        "CREATE INDEX IF NOT EXISTS idx_reports_ab_pair ON research_reports(ab_pair)"
    )


def _migrate_v9(db: sqlite3.Connection) -> None:
    """v9: recorded A/B reads (roadmap v0.9 §9.7, no peeking). `backtest --mode
    ab --record` keeps one row per fixed read: what the comparison showed then,
    under which hashes. Only these reads count toward the §9 decision."""
    db.execute(
        """CREATE TABLE IF NOT EXISTS ab_reads (
             id INTEGER PRIMARY KEY AUTOINCREMENT,
             created_at INTEGER NOT NULL,
             window_days REAL NOT NULL,
             hash_key TEXT NOT NULL,
             scored_pairs INTEGER NOT NULL,
             brier_diff REAL,
             brier_ci_low REAL,
             brier_ci_high REAL,
             log_loss_diff REAL,
             log_loss_ci_low REAL,
             log_loss_ci_high REAL,
             summary_json TEXT NOT NULL
           )"""
    )


def _migrate_v10(db: sqlite3.Connection) -> None:
    """v10: the paper runtime's heartbeat (roadmap v0.10). One row per cycle of
    `pmbot run --paper`, written at its start (running) and updated at its end.
    A running row nobody holds the lock for is a cycle whose process died."""
    db.execute(
        """CREATE TABLE IF NOT EXISTS runs (
             id INTEGER PRIMARY KEY AUTOINCREMENT,
             started_at INTEGER NOT NULL,
             finished_at INTEGER,
             status TEXT NOT NULL,
             pid INTEGER,
             version TEXT,
             steps_json TEXT NOT NULL DEFAULT '[]',
             note TEXT
           )"""
    )
    db.execute("CREATE INDEX IF NOT EXISTS idx_runs_started ON runs(started_at)")


def _migrate_v11(db: sqlite3.Connection) -> None:
    """v11: why a research run failed. A failed run is still charged its worst
    case (what it used is unknown); `error` keeps the reason, which until now
    was only printed, so a failure under cron left no trace but a spent budget."""
    if "error" not in _columns(db, "research_usage"):
        db.execute("ALTER TABLE research_usage ADD COLUMN error TEXT")


def _migrate_v12(db: sqlite3.Connection) -> None:
    """v12: autonomous paper trading (roadmap v0.11). Every runtime decision,
    traded or not, with why; the epochs the runtime P&L is measured under; and
    on each position the source and epoch of the BUY fill that opened it
    (NULL on older rows: not runtime, in no epoch)."""
    cols = _columns(db, "positions")
    if "source" not in cols:
        db.execute("ALTER TABLE positions ADD COLUMN source TEXT")
    if "epoch_id" not in cols:
        db.execute("ALTER TABLE positions ADD COLUMN epoch_id INTEGER")
    _script(
        db,
        """
CREATE TABLE IF NOT EXISTS autonomy_epochs (
  id             INTEGER PRIMARY KEY AUTOINCREMENT,
  started_at     INTEGER NOT NULL,
  settings_hash  TEXT NOT NULL,
  settings_json  TEXT NOT NULL,        -- the guarded settings and their values
  bankroll       REAL NOT NULL,        -- paper.bankroll at the start
  cash           REAL NOT NULL,        -- paper cash at the start
  inventory_json TEXT NOT NULL,        -- open paper positions at the start
  ended_at       INTEGER,
  end_reason     TEXT
);
CREATE TABLE IF NOT EXISTS autonomy_decisions (
  id               INTEGER PRIMARY KEY AUTOINCREMENT,
  run_id           INTEGER,
  created_at       INTEGER NOT NULL,
  kind             TEXT NOT NULL CHECK (kind IN ('entry','exit')),
  market_id        TEXT NOT NULL,
  report_id        INTEGER,
  position_id      INTEGER,
  review_key       INTEGER,            -- exits: the runs.id whose review said EXIT
  side             TEXT,
  shares           REAL,
  bound            REAL,
  net_edge         REAL,
  model_prob       REAL,
  market_prob      REAL,
  decision_vwap    REAL,               -- the walk the decision was sized on
  decision_book_at REAL,
  prepared_book_at REAL,
  committed_at     REAL,
  status           TEXT NOT NULL CHECK (status IN
                     ('filled','partial','pending','unfilled','rejected','skipped','abandoned')),
  reason           TEXT,
  order_ref        INTEGER,
  epoch_id         INTEGER,
  -- 1: a skip for a cycle-wide block (kill switch, degraded, anomaly, a quota
  -- or the daily loss reached). It does not use up the report: the candidate is
  -- considered again next cycle. Every other entry decision is final for it.
  blocked          INTEGER NOT NULL DEFAULT 0
);
CREATE UNIQUE INDEX IF NOT EXISTS uq_autonomy_entry
  ON autonomy_decisions(market_id, report_id) WHERE kind = 'entry' AND report_id IS NOT NULL AND blocked = 0;
CREATE UNIQUE INDEX IF NOT EXISTS uq_autonomy_exit
  ON autonomy_decisions(position_id, review_key) WHERE kind = 'exit' AND review_key IS NOT NULL;
CREATE INDEX IF NOT EXISTS idx_autonomy_decisions_time ON autonomy_decisions(created_at);
""",
    )


_DDL_V13 = """
-- One row per settled position: what the market paid, on what evidence.
CREATE TABLE IF NOT EXISTS settlements (
  id                    INTEGER PRIMARY KEY AUTOINCREMENT,
  position_id           INTEGER NOT NULL UNIQUE REFERENCES positions(id),
  market_id             TEXT NOT NULL,
  payout_yes            REAL NOT NULL,   -- what one YES share paid: 1, 0 or 0.5
  verification          TEXT NOT NULL,
  resolution_status     TEXT,
  uma_resolution_status TEXT,
  closed_time           TEXT,
  first_seen_at         INTEGER,         -- when pmbot first read this result
  settled_at            INTEGER,
  shares                REAL NOT NULL,
  pnl                   REAL,            -- as positions.realized_pnl: gross of fees
  source                TEXT NOT NULL    -- 'settle', or 'legacy' for rows made by the migration
);
CREATE INDEX IF NOT EXISTS idx_settlements_market ON settlements(market_id);

-- A verified result that cannot be booked at once, remembered between runs.
CREATE TABLE IF NOT EXISTS resolution_observations (
  market_id     TEXT PRIMARY KEY,
  reading       TEXT NOT NULL CHECK (reading IN ('split','unclear')),
  first_seen_at INTEGER NOT NULL,
  last_seen_at  INTEGER NOT NULL,
  seen_count    INTEGER NOT NULL,
  yes_price     REAL,
  no_price      REAL,
  alerted_at    INTEGER
);

-- From 0.11.2: what each open position would pay if sold into the bids.
CREATE TABLE IF NOT EXISTS position_marks (
  id             INTEGER PRIMARY KEY AUTOINCREMENT,
  position_id    INTEGER NOT NULL REFERENCES positions(id),
  snapshot_id    INTEGER,               -- the risk_snapshots row that used it
  marked_at      INTEGER NOT NULL,
  shares         REAL NOT NULL,
  covered_shares REAL,                  -- shares the bids could take
  value          REAL,                  -- NULL: the mark failed, the value is unknown
  exit_fee       REAL,                  -- NULL: the fee schedule is unknown
  last_change_at REAL,                  -- the exchange's own book timestamp
  error          TEXT
);
CREATE INDEX IF NOT EXISTS idx_position_marks ON position_marks(position_id, marked_at);

-- From 0.11.3: the search results a report was given.
CREATE TABLE IF NOT EXISTS research_evidence (
  id           INTEGER PRIMARY KEY AUTOINCREMENT,
  report_id    INTEGER NOT NULL REFERENCES research_reports(id),
  rank         INTEGER,
  url          TEXT NOT NULL,
  title        TEXT,
  query        TEXT,
  published_at TEXT,
  retrieved_at INTEGER,
  snippet      TEXT,
  content_hash TEXT,
  cited        INTEGER
);
CREATE INDEX IF NOT EXISTS idx_research_evidence_report ON research_evidence(report_id);
CREATE INDEX IF NOT EXISTS idx_fills_position ON fills(position_id);

DROP INDEX IF EXISTS uq_autonomy_entry;
CREATE UNIQUE INDEX uq_autonomy_entry
  ON autonomy_decisions(market_id, report_id)
  WHERE kind = 'entry' AND report_id IS NOT NULL AND blocked = 0 AND retryable IS NOT 1;
"""


def _migrate_v13(db: sqlite3.Connection) -> None:
    """v13: everything roadmap v0.11.1 needs, for all three of its releases (§9.1).
    0.11.1 writes settlements, resolution_observations and fills.position_id; the
    other columns stay NULL, and nothing reads them, until their release."""
    _add_columns(db, "fills", {"position_id": "INTEGER REFERENCES positions(id)"})
    _add_columns(
        db,
        "research_reports",
        {
            # 0.11.2: the market when the research started, and right after it.
            "quote_at": "INTEGER",
            "market_prob_after": "REAL",
            "quote_after_at": "INTEGER",
            "purpose": "TEXT",
            # 0.11.3
            "event_id": "TEXT",
            "raw_answer": "TEXT",
            "served_model": "TEXT",
        },
    )
    _add_columns(
        db,
        "autonomy_decisions",
        {"retryable": "INTEGER", "decision_event_id": "INTEGER"},
    )
    _add_columns(
        db, "risk_snapshots", {"valuation": "TEXT", "fee_incomplete": "INTEGER"}
    )
    _add_columns(db, "orders", {"report_id": "INTEGER"})
    _script(db, _DDL_V13)
    _link_legacy(db)


def _link_legacy(db: sqlite3.Connection) -> None:
    """Give older fills their position and settled positions their settlement,
    where the database leaves one possible answer. Nothing is guessed (§6.4, §9.2).
    No HAVING without GROUP BY: SQLite before 3.39 refuses it."""
    db.execute(
        """UPDATE fills SET position_id = (
             SELECT CASE WHEN COUNT(*) = 1 THEN MIN(p.id) END FROM positions p JOIN orders o ON o.id = fills.order_ref
             WHERE p.market_id = o.market_id AND p.side = o.side AND p.paper = (o.mode = 'paper')
               AND p.opened_at - :slack <= fills.timestamp
               AND (p.closed_at IS NULL OR fills.timestamp <= p.closed_at))
           WHERE position_id IS NULL""",
        {"slack": _LINK_SLACK_SECONDS},
    )
    paid: dict[str, float | None] = {}  # by the first RESOLUTION event of a market
    for market, payload in db.execute(
        "SELECT market_id, payload FROM audit_log WHERE type = 'RESOLUTION' ORDER BY id"
    ).fetchall():
        paid.setdefault(market, _event_payout(payload))
    unmapped = set()
    for p in db.execute(
        """SELECT id, market_id, side, settled_outcome, shares, realized_pnl, closed_at
           FROM positions WHERE status = 'settled'
             AND id NOT IN (SELECT position_id FROM settlements) ORDER BY id"""
    ).fetchall():
        id_, market, side, outcome, shares, pnl, closed_at = p
        if outcome not in (0, 0.5, 1) or side not in ("yes", "no"):
            unmapped.add(id_)
            continue
        payout_yes = float(outcome) if side == "yes" else 1.0 - outcome
        said = paid.get(market)
        if said is not None and said != payout_yes:
            unmapped.add(id_)
            continue
        db.execute(
            """INSERT INTO settlements (position_id, market_id, payout_yes, verification,
                                        settled_at, shares, pnl, source)
               VALUES (?, ?, ?, 'legacy', ?, ?, ?, 'legacy')""",
            (id_, market, payout_yes, closed_at, shares, pnl),
        )
    db.execute(
        "INSERT OR REPLACE INTO meta (key, value) VALUES (?, ?)",
        (_LEGACY_UNMAPPED, json.dumps(sorted(unmapped))),
    )


def _event_payout(payload: str) -> float | None:
    try:
        return resolution_payout(json.loads(payload))
    except (ValueError, AttributeError):
        return None


def resolution_payout(payload: dict[str, Any]) -> float | None:
    """What one YES share paid, from a RESOLUTION event: 1, 0 or 0.5 (a split).
    Events from before 0.11.1 only have yes_won."""
    paid = payload.get("payout_yes")
    if isinstance(paid, int | float) and not isinstance(paid, bool):
        return float(paid)
    won = payload.get("yes_won")
    return float(won) if isinstance(won, bool) else None


def legacy_unmapped(db: sqlite3.Connection) -> set[int]:
    """Positions settled before v13 whose payout could not be told (§9.2)."""
    r = db.execute(
        "SELECT value FROM meta WHERE key = ?", (_LEGACY_UNMAPPED,)
    ).fetchone()
    return set(json.loads(r[0])) if r else set()


def build_v12(db: sqlite3.Connection) -> None:
    """Every step up to v12, each of them safe to repeat."""
    _script(db, _DDL)
    for step in (
        _migrate_v2,
        _migrate_v3,
        _migrate_v4,
        _migrate_v5,
        _migrate_v6,
        _migrate_v7,
        _migrate_v8,
        _migrate_v9,
        _migrate_v10,
        _migrate_v11,
        _migrate_v12,
    ):
        step(db)


# --- running them ----------------------------------------------------------------


def _version(db: sqlite3.Connection) -> int:
    """0 for a database pmbot has not written to."""
    if not db.execute("SELECT 1 FROM sqlite_master WHERE name = 'meta'").fetchone():
        return 0
    r = db.execute("SELECT value FROM meta WHERE key = 'schema_version'").fetchone()
    return int(r[0]) if r else 0


def _counts(db: sqlite3.Connection) -> dict[str, int]:
    have = {r[0] for r in db.execute("SELECT name FROM sqlite_master")}
    return {
        t: int(db.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0])
        for t in _COUNTED
        if t in have
    }


def copy_database(src: Path, dest: Path) -> None:
    """SQLite's own backup: it includes what is still in the WAL."""
    a, b = sqlite3.connect(src), sqlite3.connect(dest)
    try:
        a.backup(b)
    finally:
        a.close()
        b.close()


def _backup(path: Path, version: int, want: dict[str, int]) -> Path:
    """A checked copy in backups/ beside the database. The caller holds the write
    lock, so the database cannot change between the copy and the migration."""
    folder = path.parent / "backups"
    stamp = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime())
    dest = folder / f"{path.stem}-v{version}-{stamp}-{secrets.token_hex(3)}.db"
    try:
        folder.mkdir(mode=0o700, exist_ok=True)
        os.close(os.open(dest, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600))
        copy_database(path, dest)
        b = sqlite3.connect(dest)
        try:
            check = b.execute("PRAGMA integrity_check").fetchone()[0]
            got = _counts(b)
        finally:
            b.close()
        if check != "ok":
            raise MigrationError(f"the backup failed its integrity check: {check}")
        if got != want:
            raise MigrationError(f"the backup does not match: {got}, expected {want}")
    except BaseException as e:
        for leftover in folder.glob(dest.name + "*"):
            leftover.unlink()
        if isinstance(e, sqlite3.Error | OSError):
            raise MigrationError(f"the backup failed: {e}") from e
        raise
    return dest


def file_of(db: sqlite3.Connection) -> Path | None:
    name = db.execute("PRAGMA database_list").fetchone()[2]
    return Path(name) if name else None  # None: in memory


def migrate(db: sqlite3.Connection) -> None:
    if _version(db) == SCHEMA_VERSION:
        return
    # Others may be migrating now, backup included: wait for them, not 5 s.
    wait = db.execute("PRAGMA busy_timeout").fetchone()[0]
    db.execute("PRAGMA busy_timeout = 120000")
    db.execute("BEGIN IMMEDIATE")
    try:
        version = _version(db)
        if version > SCHEMA_VERSION:
            raise MigrationError(
                f"the database is version {version}, newer than this pmbot knows "
                f"({SCHEMA_VERSION}). Install the newer pmbot, or restore a backup"
            )
        if version < SCHEMA_VERSION:
            counts, path = _counts(db), file_of(db)
            backup = None
            if path is not None and any(counts.values()):
                backup = _backup(path, version, counts)
            build_v12(db)
            _migrate_v13(db)
            db.execute(
                "INSERT OR REPLACE INTO meta (key, value) VALUES (?, ?)",
                ("schema_version", str(SCHEMA_VERSION)),
            )
            if backup is not None:
                _record(db, version, backup)
    except BaseException:
        db.execute("ROLLBACK")
        raise
    db.execute("COMMIT")
    db.execute(f"PRAGMA busy_timeout = {int(wait)}")


def _record(db: sqlite3.Connection, version: int, backup: Path) -> None:
    payload: dict[str, Any] = {
        "from": version,
        "to": SCHEMA_VERSION,
        "backup": str(backup),
        "legacy_unmapped": sorted(legacy_unmapped(db)),
    }
    db.execute(
        "INSERT INTO audit_log (timestamp, type, market_id, payload) VALUES (?, 'MIGRATION', NULL, ?)",
        (int(time.time()), json.dumps(payload)),
    )
