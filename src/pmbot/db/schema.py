"""Idempotent migrations. Bump SCHEMA_VERSION and append a step to add more.
Same schema as the TypeScript version, so an existing polymarket-bot.db keeps working.
"""

from __future__ import annotations

import sqlite3

SCHEMA_VERSION = 2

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


def migrate(db: sqlite3.Connection) -> None:
    db.executescript(_DDL)
    _migrate_v2(db)
    db.execute(
        "INSERT OR REPLACE INTO meta (key, value) VALUES (?, ?)",
        ("schema_version", str(SCHEMA_VERSION)),
    )
    db.commit()
