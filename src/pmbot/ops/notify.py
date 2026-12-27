"""Telling the owner (roadmap v0.12 §4.2), over two channels set in .env:

- PM_BOT_HEARTBEAT_URL is called after every cycle that ran. A dead-man service
  behind it alerts when the calls stop: a dead process cannot report its own death.
- PM_BOT_TELEGRAM_TOKEN and PM_BOT_TELEGRAM_CHAT get one message when a problem
  starts and one when it is over, and a summary a day. Outbound only: pmbot takes no
  command from there.

A message is sent before it is noted as sent, so one that failed is sent again at
the next cycle. No failure here reaches the cycle. Errors are named by kind only:
an HTTP client's own text holds the address, and the address holds the token."""

from __future__ import annotations

import json
import os
import re
import sqlite3
import time
from typing import Any

import httpx

from ..autonomy import steps
from ..autonomy.reconcile import find_anomalies
from ..autonomy.steps import unreviewed
from ..db import now_sec, start_of_utc_day
from ..research.roles import tokens_used
from ..risk.circuit_breaker import check_circuit_breaker
from ..risk.mandate import kill_switch_on
from ..utils.bot_config import bool_setting
from . import bounded
from .backup import daily_backup

HEARTBEAT = "PM_BOT_HEARTBEAT_URL"
TOKEN = "PM_BOT_TELEGRAM_TOKEN"
CHAT = "PM_BOT_TELEGRAM_CHAT"
TELEGRAM_API = "https://api.telegram.org"
TIMEOUT = 5.0
MAX_TEXT = 3500  # Telegram takes 4096
STUCK_AFTER = 6 * 3600  # seconds a held position may go without a usable review
LASTING = 3  # cycles in a row before a fault that often passes by itself is told
STATE = "alert_state"  # meta key: {"active": {key: text}, "day": "2027-01-02"}
EVENT = "event:"  # a key that happens once: its end is not a message

_SECRET_NAME = re.compile(r"KEY|TOKEN|SECRET|PASSPHRASE|WALLET|HEARTBEAT|TELEGRAM")


def _env(name: str) -> str:
    return (os.environ.get(name) or "").strip()


def telegram_problem() -> str | None:
    """Half a configuration, which would otherwise look like none."""
    missing = [n for n in (TOKEN, CHAT) if not _env(n)]
    return f"{missing[0]} is not set" if len(missing) == 1 else None


def telegram_on() -> bool:
    return bool(_env(TOKEN) and _env(CHAT))


def heartbeat_on() -> bool:
    return bool(_env(HEARTBEAT))


def redact(text: str) -> str:
    """No key, address or amount of money leaves in a message."""
    for name, value in os.environ.items():
        if _SECRET_NAME.search(name) and len(value.strip()) >= 6:
            text = text.replace(value.strip(), "***")
    text = re.sub(r"0x[0-9a-fA-F]{40,}", "***", text)
    return re.sub(r"\$\s?[-−]?[\d,.]*\d", "$***", text)


def _send(method: str, url: str, body: dict[str, Any] | None = None) -> str | None:
    """None when it was accepted, else what kind of failure it was."""
    try:
        code: int = bounded(
            lambda: httpx.request(method, url, json=body, timeout=TIMEOUT).status_code,
            TIMEOUT,
        )
    except Exception as e:  # noqa: BLE001 — never its text, see above
        return type(e).__name__
    return None if 200 <= code < 300 else f"HTTP {code}"


def send_heartbeat() -> str | None:
    return _send("GET", _env(HEARTBEAT))


def send_telegram(text: str) -> str | None:
    return _send(
        "POST",
        f"{TELEGRAM_API}/bot{_env(TOKEN)}/sendMessage",
        {"chat_id": _env(CHAT), "text": redact(text)[:MAX_TEXT]},
    )


# --- what is wrong ---------------------------------------------------------------------


def _lasting(db: sqlite3.Connection, run_id: int) -> dict[str, str]:
    """Faults that leave a cycle `ok`, once LASTING cycles in a row had them. A cycle
    that researched nothing says nothing about the provider: it is passed over. One
    good cycle ends it."""
    research: list[tuple[int, int, int]] = []  # tried, failed, not started
    clocks: list[bool] = []
    for (text,) in db.execute(
        "SELECT steps_json FROM runs WHERE id <= ? ORDER BY id DESC LIMIT 200",
        (run_id,),
    ):
        c = {s["name"]: s.get("counts") or {} for s in json.loads(text or "[]")}
        scan, held = c.get("scan", {}), c.get("held_refresh", {})
        failed = scan.get("research_failed", 0) + held.get("failed", 0)
        waiting = scan.get("not_started", 0) + held.get("not_started", 0)
        good = scan.get("researched", 0) + held.get("refreshed", 0)
        if (tried := good + failed + waiting) and len(research) < LASTING:
            research.append((tried, failed, waiting))
        if "reconcile" in c and len(clocks) < LASTING:
            clocks.append(bool(c["reconcile"].get("clock_unread")))
        if len(research) == len(clocks) == LASTING:
            break
    out: dict[str, str] = {}
    if len(research) == LASTING and all(f or w for _, f, w in research):
        tried, failed, waiting = research[0]
        out["research"] = (
            f"Research keeps failing ({LASTING} cycles in a row). Last: of {tried} "
            f"market(s), {failed} failed, {waiting} not started (provider busy)"
        )
    if len(clocks) == LASTING and all(clocks):
        out["clock"] = (
            f"The exchange's clock could not be read for {LASTING} cycles in a row: "
            "this machine's clock is not checked"
        )
    return out


def conditions(db: sqlite3.Connection, cycle: Any) -> dict[str, str]:
    """The problems there are now, by a key that stays the same while one lasts."""
    out: dict[str, str] = {}
    if cycle.status == "partial":
        failed = ", ".join(
            f"{s.name} failed ({(s.error or '').split(':')[0]})"
            for s in cycle.steps
            if s.status == "failed"
        )
        out["cycle:partial"] = f"Cycle #{cycle.run_id}: {failed}"
    prev = db.execute(
        "SELECT id, status FROM runs WHERE id < ? ORDER BY id DESC LIMIT 1",
        (cycle.run_id,),
    ).fetchone()
    if prev is not None and prev["status"] == "running":
        out[f"{EVENT}crashed:{prev['id']}"] = f"Cycle #{prev['id']} crashed halfway"
    if kill_switch_on():
        out["kill"] = "Kill switch is on: nothing new is opened"
    out |= _lasting(db, cycle.run_id)
    if not steps.autonomy_on():
        if blocked := steps.current().research_blocked:  # else: degraded, below
            out["research:blocked"] = f"Research blocked: {blocked}"
        return out
    if reason := steps.degraded_reason(db, steps.current()):
        out["degraded"] = f"Degraded, nothing new is opened: {reason}"
    if check_circuit_breaker(db, "paper").active:
        out["breaker"] = "Circuit breaker is on: nothing new is opened"
    for a in find_anomalies(db):
        ids = (a.position_id, a.decision_id, a.order_ref)
        which = a.detail if ids == (None, None, None) else ids
        out[f"anomaly:{a.kind}:{which}"] = f"Anomaly: {a.detail}"
    for u in unreviewed(db):
        if now_sec() - u.since >= STUCK_AFTER:
            out[f"stuck:{u.position_id}"] = (
                f"No usable review of {u.name} for {STUCK_AFTER // 3600} h or more, "
                f"so its exit cannot be judged: {u.reason}"
            )
    return out


def _summary(db: sqlite3.Connection) -> str:
    """Yesterday (UTC) in counts. No result: looking at one is not allowed (P3)."""
    end = start_of_utc_day()
    span = (end - 86_400, end)

    def n(sql: str) -> int:
        return int(db.execute(sql, span).fetchone()[0])

    cycles = db.execute(
        "SELECT status, COUNT(*) FROM runs WHERE started_at >= ? AND started_at < ?"
        " GROUP BY status ORDER BY status",
        span,
    ).fetchall()
    traded = (
        "SELECT COUNT(*) FROM autonomy_decisions WHERE created_at >= ? AND created_at < ?"
        " AND status IN ('filled','partial') AND kind = "
    )
    reports = n(
        "SELECT COUNT(*) FROM research_reports WHERE created_at >= ? AND created_at < ?"
        " AND shadow = 0"
    )
    failed = n(
        "SELECT COUNT(*) FROM research_usage WHERE created_at >= ? AND created_at < ?"
        " AND error IS NOT NULL"
    )
    calls, searches = db.execute(
        "SELECT COALESCE(SUM(llm_calls), 0), COALESCE(SUM(web_searches), 0)"
        " FROM research_usage WHERE created_at >= ? AND created_at < ?",
        span,
    ).fetchone()
    t = tokens_used(db, *span)
    unknown = f"{t['unknown']} run{'s' if t['unknown'] > 1 else ''}"
    return (
        f"{time.strftime('%Y-%m-%d', time.gmtime(span[0]))} (UTC)\n"
        f"Cycles: {', '.join(f'{c[1]} {c[0]}' for c in cycles) or 'none'}\n"
        f"Entries {n(traded + repr('entry'))} · exits {n(traded + repr('exit'))}\n"
        f"Research: {reports} reports, {failed} failed\n"
        f"Used: {calls} LLM calls, {searches} searches"
        + (" (a failed run at its worst case)\n" if failed else "\n")
        + f"Tokens: {t['input']:,} in, {t['output']:,} out"
        + (f" ({unknown} without a full count)" if t["unknown"] else "")
    )


def _tell(db: sqlite3.Connection, cycle: Any, backup_error: str | None) -> str | None:
    """Send what changed since the last message that arrived."""
    row = db.execute("SELECT value FROM meta WHERE key = ?", (STATE,)).fetchone()
    old = json.loads(row[0]) if row else {}
    was: dict[str, str] = old.get("active", {})
    if cycle.status == "blocked":
        # Nothing else was looked at: what was wrong before still is.
        now = {
            **was,
            "cycle:blocked": f"Cycle #{cycle.run_id}: blocked by a config problem",
        }
    else:
        now = conditions(db, cycle)
    if backup_error:
        now["backup"] = f"The daily backup failed: {backup_error}"
    today = time.strftime("%Y-%m-%d", time.gmtime(now_sec()))
    parts = []
    if new := [t for k, t in now.items() if k not in was]:
        parts.append("\n".join(["⚠ Problem", *(f"• {t}" for t in new)]))
    if over := [t for k, t in was.items() if k not in now and not k.startswith(EVENT)]:
        parts.append("\n".join(["✓ Over", *(f"• {t}" for t in over)]))
    if old.get("day", today) != today:
        parts.append(_summary(db))
    if parts and (why := send_telegram("pmbot\n" + "\n\n".join(parts))):
        return why
    # What was told stays as it was told, so its end names the same thing.
    state = {"active": {k: was.get(k, redact(t)) for k, t in now.items()}, "day": today}
    if state != old:
        db.execute(
            "INSERT OR REPLACE INTO meta (key, value) VALUES (?, ?)",
            (STATE, json.dumps(state)),
        )
    return None


def after_cycle(db: sqlite3.Connection, cycle: Any) -> list[str]:
    """The day's backup, the alerts, the heartbeat. Returns what went wrong, for the
    log; raises nothing. An interrupted cycle is someone stopping it: nothing is sent.
    """
    if cycle.status == "interrupted":
        return []
    out: list[str] = []
    backup_error = None
    try:
        daily_backup(db)
    except Exception as e:  # noqa: BLE001
        backup_error = (
            f"{type(e).__name__}: {getattr(e, 'strerror', None) or 'see the log'}"
        )
        out.append(f"daily backup failed: {type(e).__name__}: {e}")
    try:
        if telegram_on() and bool_setting("runtime.alerts"):
            if why := _tell(db, cycle, backup_error):
                out.append(f"alert not delivered ({why}); the next cycle tries again")
        elif problem := telegram_problem():
            out.append(f"no Telegram alerts: {problem}")
    except Exception as e:  # noqa: BLE001
        out.append(f"alerts failed: {type(e).__name__}")
    if heartbeat_on() and cycle.status != "blocked" and (why := send_heartbeat()):
        out.append(f"heartbeat not delivered ({why})")
    return out
