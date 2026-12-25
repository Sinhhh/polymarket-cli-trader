"""Idempotent migrations. Bump SCHEMA_VERSION and append a step to add more.
Same schema as the TypeScript version, so an existing polymarket-bot.db keeps working.
"""

from __future__ import annotations

import sqlite3

SCHEMA_VERSION = 12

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
    db.executescript(_DDL_V3)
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
    db.executescript("""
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
""")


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
    db.execute("""CREATE TABLE IF NOT EXISTS ab_reads (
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
           )""")


def _migrate_v10(db: sqlite3.Connection) -> None:
    """v10: the paper runtime's heartbeat (roadmap v0.10). One row per cycle of
    `pmbot run --paper`, written at its start (running) and updated at its end.
    A running row nobody holds the lock for is a cycle whose process died."""
    db.execute("""CREATE TABLE IF NOT EXISTS runs (
             id INTEGER PRIMARY KEY AUTOINCREMENT,
             started_at INTEGER NOT NULL,
             finished_at INTEGER,
             status TEXT NOT NULL,
             pid INTEGER,
             version TEXT,
             steps_json TEXT NOT NULL DEFAULT '[]',
             note TEXT
           )""")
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
    db.executescript("""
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
""")


def migrate(db: sqlite3.Connection) -> None:
    db.executescript(_DDL)
    _migrate_v2(db)
    _migrate_v3(db)
    _migrate_v4(db)
    _migrate_v5(db)
    _migrate_v6(db)
    _migrate_v7(db)
    _migrate_v8(db)
    _migrate_v9(db)
    _migrate_v10(db)
    _migrate_v11(db)
    _migrate_v12(db)
    db.execute(
        "INSERT OR REPLACE INTO meta (key, value) VALUES (?, ?)",
        ("schema_version", str(SCHEMA_VERSION)),
    )
    db.commit()
