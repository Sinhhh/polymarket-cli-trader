"""Where historical events go.

- Compact events (forecast, decision, scan signal, resolution, review
  observation) go into the existing SQLite `audit_log` table, in the same
  connection and transaction as the production write they describe.
- Order-book snapshots, the bulky part, are appended to daily JSONL files under
  PM_BOT_HOME/snapshots/YYYY-MM-DD.jsonl (UTC day; not under `history`, which is
  the REPL history file). An event refers to its
  snapshot by `snapshot_id`, whose first 8 characters are that day.

Recording is best effort: a failure to record never stops analyze, scan,
settle or review; the caller gets the error back and shows it as a warning.
Retention: files are never deleted automatically. Each one is a self-contained
day; delete or archive old days by hand."""

from __future__ import annotations

import json
import os
import sqlite3
import time
import uuid
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from ..db.repo import audit
from ..utils.bot_config import bool_setting
from ..utils.paths import app_path, ensure_app_home
from .versions import EVENT_SCHEMA_VERSION

# Event types written to audit_log.
FORECAST = "RESEARCH"  # one per genuinely new research report (type kept from before)
DECISION = "DECISION"
SCAN_SIGNAL = "SCAN_SIGNAL"
RESOLUTION = "RESOLUTION"
REVIEW_OBSERVATION = "REVIEW_OBSERVATION"
FILL_CHECK = "FILL_CHECK"  # the book again shortly after a runtime paper fill
SHADOW_OPEN = "SHADOW_OPEN"  # a hypothetical position opened from a passing decision
ARB_SCAN = "ARB_SCAN"  # one arb-scan: structural events checked and their basket quotes


def history_enabled() -> bool:
    return bool_setting("history.enabled")


def record_event(
    db: sqlite3.Connection, type_: str, market_id: str | None, payload: dict[str, Any]
) -> str | None:
    """Append one event to audit_log. Returns an error message instead of raising."""
    return record_event_id(db, type_, market_id, payload)[1]


def record_event_id(
    db: sqlite3.Connection, type_: str, market_id: str | None, payload: dict[str, Any]
) -> tuple[int | None, str | None]:
    """Like record_event, returning (event id, error)."""
    try:
        audit(db, type_, market_id, {"v": EVENT_SCHEMA_VERSION, **payload})
        return int(db.execute("SELECT last_insert_rowid()").fetchone()[0]), None
    except (sqlite3.Error, TypeError, ValueError) as err:
        return None, f"{type_} event not recorded: {err}"


def events(
    db: sqlite3.Connection,
    type_: str,
    market_id: str | None = None,
    since: int | None = None,
) -> list[dict[str, Any]]:
    """Recorded events of one type, oldest first, with the payload decoded.
    Rows whose payload is not valid JSON are skipped."""
    sql = "SELECT id, timestamp, market_id, payload FROM audit_log WHERE type = ?"
    params: list[Any] = [type_]
    if market_id is not None:
        sql += " AND market_id = ?"
        params.append(market_id)
    if since is not None:
        sql += " AND timestamp >= ?"
        params.append(since)
    out = []
    for r in db.execute(sql + " ORDER BY timestamp ASC, id ASC", params).fetchall():
        try:
            payload = json.loads(r[3])
        except (TypeError, ValueError):
            continue
        if isinstance(payload, dict):
            out.append(
                {"id": r[0], "timestamp": r[1], "market_id": r[2], "payload": payload}
            )
    return out


# ── JSONL snapshot files ─────────────────────────────────────────────────────
def books_dir() -> Path:
    return app_path("snapshots")


def _day(ts: float) -> str:
    return time.strftime("%Y-%m-%d", time.gmtime(ts))


def new_snapshot_id(ts: float) -> str:
    return f"{time.strftime('%Y%m%d', time.gmtime(ts))}-{uuid.uuid4().hex[:12]}"


def _ensure_dir(path: Path) -> None:
    ensure_app_home()
    for d in (path.parent, path):
        if not d.exists():
            d.mkdir(mode=0o700, exist_ok=True)


def append_snapshot(record: dict[str, Any], ts: float) -> str | None:
    """Append one record as a single line. A previous write cut off mid-line
    (crash, full disk) is closed with a newline first, so it stays one bad line
    instead of corrupting this record too. Returns an error message or None."""
    try:
        d = books_dir()
        _ensure_dir(d)
        path = d / f"{_day(ts)}.jsonl"
        line = json.dumps(record, separators=(",", ":"), default=str) + "\n"
        fd = os.open(path, os.O_RDWR | os.O_APPEND | os.O_CREAT, 0o600)
        try:
            size = os.fstat(fd).st_size
            if size:
                os.lseek(fd, size - 1, os.SEEK_SET)
                if os.read(fd, 1) != b"\n":
                    line = "\n" + line
            os.write(fd, line.encode())
        finally:
            os.close(fd)
        return None
    except OSError as err:
        return f"order-book snapshot not written: {err}"


@dataclass
class SnapshotRead:
    records: list[dict[str, Any]]
    bad_lines: int


def read_snapshot_file(path: Path) -> SnapshotRead:
    """All well-formed records of one file; malformed or partial lines are counted
    and skipped, never fatal."""
    records: list[dict[str, Any]] = []
    bad = 0
    try:
        with open(path, encoding="utf-8", errors="replace") as f:
            for raw in f:
                raw = raw.strip()
                if not raw:
                    continue
                try:
                    rec = json.loads(raw)
                except ValueError:
                    bad += 1
                    continue
                if isinstance(rec, dict):
                    records.append(rec)
                else:
                    bad += 1
    except FileNotFoundError:
        pass
    return SnapshotRead(records, bad)


def iter_snapshot_files() -> Iterator[Path]:
    d = books_dir()
    if d.is_dir():
        yield from sorted(d.glob("*.jsonl"))


def find_snapshot(snapshot_id: str) -> dict[str, Any] | None:
    """Look a snapshot up by id; its day prefix names the file."""
    day = snapshot_id[:8]
    if len(day) != 8 or not day.isdigit():
        return None
    path = books_dir() / f"{day[:4]}-{day[4:6]}-{day[6:]}.jsonl"
    for rec in read_snapshot_file(path).records:
        if rec.get("snapshot_id") == snapshot_id:
            return rec
    return None
