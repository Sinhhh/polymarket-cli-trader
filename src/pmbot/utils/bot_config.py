"""Runtime settings, persisted to ~/.polymarket-bot/config.json and edited with
`pmbot config <key> [value]`. Defaults mirror the Kalshi bot's, translated to
Polymarket units (dollars and 0–1 prices instead of cents)."""

from __future__ import annotations

import json
import math
import os
import re
import threading
from collections.abc import Callable, Iterator
from contextlib import contextmanager, nullcontext
from dataclasses import dataclass
from typing import Any

from .locks import LockTimeoutError, config_lock, order_lock
from .paths import app_path, write_atomic

SettingValue = str | float | int | bool

DEFAULT_SETTINGS: dict[str, SettingValue] = {
    "risk.kelly_multiplier": 0.5,  # half-Kelly
    "risk.kelly_multiplier_uncertain": 0.25,  # quarter-Kelly when the research estimate is uncertain
    "risk.max_position_pct": 0.1,  # of available bankroll per position
    "risk.min_edge_threshold": 0.05,  # 5pp — below this the edge is within model error
    "risk.max_spread": 0.05,  # $0.05 bid/ask spread
    "risk.min_volume_24h": 1000,  # dollars
    "risk.max_per_category": 3,
    "risk.max_positions": 10,
    "risk.max_drawdown": 0.2,
    "risk.max_edge": 0.3,  # 30pp — a bigger gap to the crowd is far more often a model error (e.g. inverted probability) than alpha
    "risk.min_market_prob": 0.03,  # below/above these the market is near-certain: no room for edge
    "risk.max_market_prob": 0.97,
    "risk.daily_loss_limit": 200,  # dollars, circuit breaker
    "risk.liquidity_spread_threshold": 0.03,
    "risk.liquidity_volume_threshold": 5000,
    "risk.liquidity_haircut": 0.5,
    "risk.max_book_age_seconds": 30,  # an order book older than this is not used to size
    "risk.max_quote_gap": 0.02,  # warn when the Gamma quote and the CLOB best ask differ by more
    "risk.max_mark_age_seconds": 300,  # an open paper position is priced again on its book after this
    "risk.max_snapshot_age_seconds": 300,  # a risk snapshot older than this never approves a BUY
    "risk.wallet_index_lag_seconds": 300,  # live buys this recent count even if the wallet does not show them yet
    "orders.unknown_grace_seconds": 120,  # sync marks an unknown order rejected when the exchange has no trace of it after this
    "orders.max_sync_age_seconds": 600,  # a live BUY needs a clean sync at most this old
    "live.dedicated_wallet": False,  # the wallet is only pmbot's: an order or position it did not make turns the kill switch on
    "live.max_total_loss": 0,  # dollars; `sync` turns the kill switch on when the live account has lost this in all (0 = off)
    "orders.auto_sync": True,  # a live BUY runs `sync` itself when the last one is too old or not clean
    "mandate.kill_switch": False,
    "mandate.max_shares_per_order": 500,
    "mandate.max_notional_per_order": 100,  # dollars at risk per order
    "mandate.max_daily_loss": 50,  # dollars of realized loss today
    "mandate.max_total_exposure": 500,  # dollars in open positions + open buy orders, per account
    "research.max_age_hours": 24,  # default cache TTL ceiling
    "research.effort": "high",
    "research.daily_limit": 50,  # markets researched per UTC day, whatever research.mode (each run = LLM + web search spend); held refreshes come on top, 0 = no research at all
    "research.mode": "single",  # single: one research call; roles: researcher + resolution analyst + adversarial reviewer
    "research.search": "provider",  # Claude only: provider = Anthropic's web search tool (paid per search); tavily = Tavily results in the prompt
    "research.tavily_depth": "advanced",  # advanced (2 Tavily credits a search) or basic (1)
    "research.ab_fraction": 0,  # share of research runs also run in the other mode as a shadow, for the A/B comparison (0 = off)
    "research.ab_read_every_days": 30,  # backtest --mode ab --record: at most one recorded read per this many days (roadmap v0.9 §9.7)
    "runtime.scan_limit": 20,  # pmbot run --paper: markets per scan
    "runtime.closing_within_days": 30,  # pmbot run --paper: only markets closing within this many days (0 = all)
    "runtime.expected_interval_min": 60,  # pmbot run --status: how often the runtime is scheduled (flags a missed run)
    "runtime.active_hours": "",  # pmbot run --status: local hours the runtime is scheduled, e.g. "8-17" (empty = every hour); a missed run is only flagged inside them
    "research.max_llm_calls_per_day": 250,  # provider calls per UTC day, continuations included (single at daily_limit fits)
    "research.max_web_searches_per_day": 400,  # web searches per UTC day (Claude web_search uses, Tavily queries)
    "research.max_price_move": 0.05,  # 5pp — a cached report is stale once the market moved this far since it was made
    "research.max_method_spread": 0.25,  # methods further apart than this → "methods disagree" (heuristic)
    "research.max_range_width": 0.2,  # plausible range wider than this → uncertain estimate (heuristic)
    "review.min_hold_edge": 0.02,  # below this, holding barely beats selling now → REASSESS
    "review.exit_edge_buffer": 0.01,  # EXIT only when selling beats holding by more than this
    "review.ending_soon_hours": 24,  # WATCH positions this close to their expected end
    "history.enabled": True,  # record point-in-time forecast, decision and resolution events
    "history.book_levels": 5,
    "shadow.enabled": True,  # open a shadow position for every analyze decision that passes the gates  # order-book levels per side kept in a snapshot (0 = no book snapshots)
    "model": "",  # overrides DEFAULT_MODEL when set
    "scan.interval": 60,  # minutes
    "scan.limit": 25,  # markets per scan
    "scan.min_liquidity": 10000,
    "alerts.min_edge": 0.05,
    "paper.bankroll": 1000,  # starting paper balance, dollars (also the sizing bankroll without a wallet)
    "autonomy.paper": False,  # pmbot run --paper places and closes paper positions on its own (roadmap v0.11)
    "autonomy.max_entries_per_cycle": 2,  # new runtime positions per cycle
    "autonomy.max_entries_per_day": 5,  # new runtime positions per UTC day
    "autonomy.max_held_refreshes_per_day": 6,  # research runs per UTC day on positions already held, on top of research.daily_limit
    "autonomy.max_open_positions": 10,  # open runtime positions (also bounded by risk.max_positions)
    "autonomy.min_net_edge": 0.05,  # net edge at the walked price to open (never below risk.min_edge_threshold)
    "autonomy.max_prepare_age_seconds": 5,  # a prepared runtime order older than this at commit is refused
    "autonomy.max_entry_slippage": 0.02,  # an entry decided again because the book moved may raise its limit by at most this
    "autonomy.max_exit_slippage": 0.02,  # an exit walked VWAP this far below the review's value is refused (book moved)
    "runtime.alerts": True,  # pmbot run: Telegram messages, when the bot is set up in .env
    "runtime.backup_keep": 14,  # pmbot run: daily database backups kept in backups/ (0 = make none, delete none)
    "autonomy.evidence_plan": "",  # SHA-256 of the approved evidence plan; empty = the epoch is a rehearsal and nothing in it counts
}


@dataclass(frozen=True)
class Range:
    """Valid values of a numeric setting: lo (open or closed) to hi (None = no
    upper bound); `integer` for counts."""

    lo: float
    hi: float | None = None
    lo_open: bool = False
    hi_open: bool = False
    integer: bool = False
    label: str = ""

    def problem(self, key: str, n: float) -> str | None:
        if self.integer and not float(n).is_integer():
            return f"{key} must be a whole number, is {n:g}"
        low_ok = n > self.lo if self.lo_open else n >= self.lo
        high_ok = self.hi is None or (n < self.hi if self.hi_open else n <= self.hi)
        if low_ok and high_ok:
            return None
        lo = f"{'(' if self.lo_open else '['}{self.lo:g}"
        hi = "∞)" if self.hi is None else f"{self.hi:g}{')' if self.hi_open else ']'}"
        what = f"{self.label} in " if self.label else "in "
        return f"{key} must be {what}{lo}, {hi}, is {n:g}"


_FRACTION = Range(0, 1, lo_open=True, label="a fraction")  # (0, 1]
_PROB = Range(0, 1, hi_open=True, label="a fraction")  # [0, 1)
_POSITIVE = Range(0, lo_open=True)  # (0, ∞)
_NON_NEGATIVE = Range(0)  # [0, ∞)
_COUNT = Range(1, integer=True)  # 1, 2, …
_COUNT0 = Range(0, integer=True)  # 0, 1, …

# Every numeric setting's valid range: `config set` refuses a value outside it,
# and a stored value outside it is a config problem that refuses BUYs.
SETTING_RANGES: dict[str, Range] = {
    "risk.kelly_multiplier": _FRACTION,
    "risk.kelly_multiplier_uncertain": _FRACTION,
    "risk.max_position_pct": _FRACTION,
    "risk.min_edge_threshold": _PROB,
    "risk.max_spread": _FRACTION,
    "risk.min_volume_24h": _NON_NEGATIVE,
    "risk.max_per_category": _COUNT0,  # 0 = no new positions: restrictive, allowed
    "risk.max_positions": _COUNT0,
    "risk.max_drawdown": _FRACTION,
    "risk.max_edge": _FRACTION,
    "risk.min_market_prob": _PROB,
    "risk.max_market_prob": Range(0, 1, lo_open=True),
    "risk.daily_loss_limit": _POSITIVE,
    "risk.liquidity_spread_threshold": _FRACTION,
    "risk.liquidity_volume_threshold": _NON_NEGATIVE,
    "risk.liquidity_haircut": _FRACTION,
    "risk.max_book_age_seconds": _POSITIVE,
    "risk.max_quote_gap": _FRACTION,
    "risk.max_mark_age_seconds": _POSITIVE,
    "risk.max_snapshot_age_seconds": _POSITIVE,
    "risk.wallet_index_lag_seconds": _NON_NEGATIVE,
    "live.max_total_loss": _NON_NEGATIVE,
    "orders.unknown_grace_seconds": _NON_NEGATIVE,
    "orders.max_sync_age_seconds": _POSITIVE,
    "autonomy.max_entries_per_cycle": _COUNT0,
    "autonomy.max_entries_per_day": _COUNT0,
    "autonomy.max_held_refreshes_per_day": _COUNT0,
    "autonomy.max_open_positions": _COUNT0,
    "autonomy.min_net_edge": _PROB,
    "autonomy.max_prepare_age_seconds": _POSITIVE,
    "autonomy.max_entry_slippage": _PROB,
    "autonomy.max_exit_slippage": _PROB,
    "mandate.max_shares_per_order": _POSITIVE,
    "mandate.max_notional_per_order": _POSITIVE,
    "mandate.max_daily_loss": _POSITIVE,
    "mandate.max_total_exposure": _POSITIVE,
    "research.max_age_hours": _POSITIVE,
    "research.daily_limit": _COUNT0,
    "research.max_llm_calls_per_day": _COUNT0,
    "research.ab_fraction": Range(0, 1, label="a fraction"),
    "research.ab_read_every_days": _COUNT,
    "runtime.backup_keep": _COUNT0,
    "runtime.scan_limit": _COUNT,
    "runtime.closing_within_days": _NON_NEGATIVE,
    "runtime.expected_interval_min": Range(15),
    "research.max_web_searches_per_day": _COUNT0,
    "research.max_price_move": _FRACTION,
    "research.max_method_spread": _FRACTION,
    "research.max_range_width": _FRACTION,
    "review.min_hold_edge": _FRACTION,
    "review.exit_edge_buffer": _FRACTION,
    "review.ending_soon_hours": _NON_NEGATIVE,
    "history.book_levels": _COUNT0,
    "scan.interval": _POSITIVE,
    "scan.limit": _COUNT,
    "scan.min_liquidity": _NON_NEGATIVE,
    "alerts.min_edge": _PROB,
    "paper.bankroll": _POSITIVE,
}


def _pair_problems(get: Any) -> list[str]:
    """Settings that are each valid but contradict each other."""
    out = []
    lo, hi = get("risk.min_market_prob"), get("risk.max_market_prob")
    if _is_num(lo) and _is_num(hi) and lo >= hi:
        out.append(
            f"risk.min_market_prob ({lo:g}) must be below risk.max_market_prob ({hi:g})"
        )
    base, unc = get("risk.kelly_multiplier"), get("risk.kelly_multiplier_uncertain")
    if _is_num(base) and _is_num(unc) and unc > base:
        out.append(
            f"risk.kelly_multiplier_uncertain ({unc:g}) must not exceed risk.kelly_multiplier ({base:g})"
        )
    return out


def _is_num(v: Any) -> bool:
    return isinstance(v, int | float) and not isinstance(v, bool) and math.isfinite(v)


_TRUE = re.compile(r"(true|1|yes|on)", re.IGNORECASE)
_FALSE = re.compile(r"(false|0|no|off)", re.IGNORECASE)


@dataclass(frozen=True)
class _Stored:
    """config.json as read once: its values, or why it cannot be trusted."""

    values: dict[str, Any]
    error: str | None = None
    # (inode, size, mtime) of the file read, to notice another process's write.
    signature: tuple[int, int, int] | None = None


_cache: _Stored | None = None
_pinned = threading.local()  # .stored: see pinned_settings()

# Settings that cannot change whether or how a position is opened or closed.
# Everything else is guarded: written under order.lock, so never in the middle of
# a BUY, and a BUY prepared under other values is refused (roadmap v0.11.1 §4.3).
UNGUARDED: frozenset[str] = frozenset(
    {
        "mandate.kill_switch",  # `kill` / `resume` have their own protocol
        # Read by `sync`, never by an order: they decide when it turns the switch on.
        "live.dedicated_wallet",
        "live.max_total_loss",
        # How much is researched, not how a report is used.
        "research.daily_limit",
        "research.max_llm_calls_per_day",
        "research.max_web_searches_per_day",
        "research.ab_fraction",
        "research.ab_read_every_days",
        "runtime.scan_limit",
        "runtime.closing_within_days",
        "runtime.expected_interval_min",
        "runtime.active_hours",
        "runtime.alerts",
        "runtime.backup_keep",
        "history.enabled",
        "history.book_levels",
        "shadow.enabled",
        "scan.interval",
        "scan.limit",
        "scan.min_liquidity",
        "alerts.min_edge",
    }
)
# Unguarded, yet they change which markets are looked at: the runtime records a
# change to one of them, to be reported with the result (roadmap v0.11.1 §10.3).
RESEARCH_BUDGET: tuple[str, ...] = (
    "research.daily_limit",
    "research.max_llm_calls_per_day",
    "research.max_web_searches_per_day",
    "research.ab_fraction",
    "runtime.scan_limit",
    "runtime.closing_within_days",
    "scan.min_liquidity",
)
SETTING_LOCK_WAIT = 15.0  # seconds


def is_guarded(key: str) -> bool:
    return key not in UNGUARDED


def guarded_settings() -> dict[str, SettingValue]:
    return {k: get_bot_setting(k) for k in sorted(DEFAULT_SETTINGS) if is_guarded(k)}


def _config_file() -> Any:
    return app_path("config.json")


def _signature(st: os.stat_result) -> tuple[int, int, int]:
    return st.st_ino, st.st_size, st.st_mtime_ns


def _read() -> _Stored:
    path = _config_file()
    try:
        with open(path, encoding="utf-8") as f:
            sig = _signature(os.fstat(f.fileno()))
            text = f.read()
    except FileNotFoundError:
        return _Stored({})
    except (OSError, ValueError) as e:
        return _Stored({}, f"{path} cannot be read ({type(e).__name__}: {e})")
    try:
        data = json.loads(text)
    except ValueError as e:
        return _Stored({}, f"{path} cannot be read ({type(e).__name__}: {e})", sig)
    if not isinstance(data, dict):
        return _Stored({}, f"{path} cannot be read (not a JSON object)", sig)
    return _Stored(data, None, sig)


def _load() -> _Stored:
    """The stored settings, read again when the file changed. A file that cannot
    be read or parsed gives the defaults for reading AND records why
    (`config_problem()`): new exposure is refused until it is fixed, so a damaged
    file cannot silently release the user's risk limits."""
    global _cache
    pinned: _Stored | None = getattr(_pinned, "stored", None)
    if pinned is not None:
        return pinned
    try:
        now: tuple[int, int, int] | None = _signature(os.stat(_config_file()))
    except OSError:
        now = None
    if _cache is None or _cache.signature != now or (_cache.error and now is None):
        _cache = _read()
    return _cache


@contextmanager
def pinned_settings() -> Iterator[None]:
    """Read config.json from disk now, and use that one copy in this thread until
    the block ends. A BUY commits inside one."""
    _pinned.stored = _read()
    try:
        yield
    finally:
        _pinned.stored = None


# Text settings that only take one of a few values.
SETTING_CHOICES: dict[str, tuple[str, ...]] = {
    "research.mode": ("single", "roles"),
    "research.search": ("provider", "tavily"),
    "research.tavily_depth": ("basic", "advanced"),
}


def _choice_problem(key: str, v: Any) -> str | None:
    allowed = SETTING_CHOICES.get(key)
    if allowed is None or v in allowed:
        return None
    return f"{key} must be one of {', '.join(allowed)}, is {json.dumps(v)}"


def parse_active_hours(v: str) -> tuple[int, int] | None:
    """runtime.active_hours: "" (every hour) gives None; "8-17" gives (8, 17),
    local hours, both included (08:00 to 17:59). A window may wrap midnight
    ("22-6"). Raises ValueError on anything else."""
    text = v.strip()
    if not text:
        return None
    m = re.fullmatch(r"(\d{1,2})\s*-\s*(\d{1,2})", text)
    if not m:
        raise ValueError(f'expected hours like "8-17", got "{v}"')
    start, end = int(m[1]), int(m[2])
    if start > 23 or end > 23:
        raise ValueError(f"hours must be 0-23, got {start}-{end}")
    return start, end


def parse_plan_hash(v: str) -> str:
    """autonomy.evidence_plan: "" or a SHA-256 in lower-case hex."""
    if v and not re.fullmatch(r"[0-9a-f]{64}", v):
        raise ValueError(
            f'expected the SHA-256 of the plan file (`sha256sum <file>`), got "{v}"'
        )
    return v


# Text settings with a format: key -> parser that raises ValueError.
SETTING_FORMATS: dict[str, Any] = {
    "runtime.active_hours": parse_active_hours,
    "autonomy.evidence_plan": parse_plan_hash,
}


def _format_problem(key: str, v: Any) -> str | None:
    parse = SETTING_FORMATS.get(key)
    if parse is None or not isinstance(v, str):
        return None
    try:
        parse(v)
    except ValueError as err:
        return f"{key}: {err}"
    return None


def _type_problem(key: str, v: Any) -> str | None:
    d = DEFAULT_SETTINGS[key]
    if isinstance(d, bool):
        return (
            None
            if isinstance(v, bool)
            else f"{key} must be true or false, is {json.dumps(v)}"
        )
    if isinstance(d, int | float):
        ok = isinstance(v, int | float) and not isinstance(v, bool) and math.isfinite(v)
        return None if ok else f"{key} must be a number, is {json.dumps(v)}"
    return None if isinstance(v, str) else f"{key} must be text, is {json.dumps(v)}"


def stored_settings() -> dict[str, Any]:
    """The values in config.json as stored (a copy), defaults not applied."""
    return dict(_load().values)


def config_unreadable() -> bool:
    return _load().error is not None


def _range_problem(key: str, v: Any) -> str | None:
    rng = SETTING_RANGES.get(key)
    return rng.problem(key, float(v)) if rng and _is_num(v) else None


def config_problem() -> str | None:
    """Why the stored settings cannot be trusted, or None: config.json cannot be
    read, a known setting is stored with the wrong type (it would otherwise
    fall back to its default without a word) or outside its SETTING_RANGES, or
    two settings contradict each other. Unknown keys are ignored."""
    if error := _load().error:
        return error
    stored = _load().values
    problems = [
        p
        for k, v in stored.items()
        if k in DEFAULT_SETTINGS
        and (
            p := _type_problem(k, v)
            or _range_problem(k, v)
            or _choice_problem(k, v)
            or _format_problem(k, v)
        )
    ]
    if not problems:
        merged = {**DEFAULT_SETTINGS, **stored}
        problems = _pair_problems(merged.get)
    if problems:
        return f"{_config_file()}: " + "; ".join(problems[:3])
    return None


def is_setting_key(key: str) -> bool:
    return key in DEFAULT_SETTINGS


def get_bot_setting(key: str) -> SettingValue:
    v = _load().values.get(key)
    return DEFAULT_SETTINGS[key] if v is None else v


def num_setting(key: str) -> float:
    """Numeric setting; falls back to the default if the stored value is not a finite number."""
    v = get_bot_setting(key)
    try:
        n = float(v)
    except (TypeError, ValueError):
        n = math.nan
    if math.isfinite(n) and not isinstance(v, bool):
        return n
    d = DEFAULT_SETTINGS[key]
    return float(d) if isinstance(d, int | float) and not isinstance(d, bool) else 0.0


def bool_setting(key: str) -> bool:
    v = get_bot_setting(key)
    return v if isinstance(v, bool) else bool(_TRUE.fullmatch(str(v)))


def str_setting(key: str) -> str:
    return str(get_bot_setting(key))


def coerce_setting(key: str, raw: str) -> SettingValue:
    """Coerce a CLI string into the type of the setting's default."""
    d = DEFAULT_SETTINGS[key]
    if isinstance(d, bool):
        if _TRUE.fullmatch(raw):
            return True
        if _FALSE.fullmatch(raw):
            return False
        raise ValueError(f'{key} expects true/false, got "{raw}"')
    if isinstance(d, int | float):
        try:
            n = float(raw)
        except ValueError:
            n = math.nan
        if not math.isfinite(n):
            raise ValueError(f'{key} expects a number, got "{raw}"')
        rng = SETTING_RANGES.get(key)
        problem = rng.problem(key, n) if rng else None
        if problem:
            raise ValueError(problem)
        v: SettingValue = int(n) if n.is_integer() and isinstance(d, int) else n
        stored = {**DEFAULT_SETTINGS, **_load().values, key: v}
        pairs = [p for p in _pair_problems(stored.get) if key in p]
        if pairs:
            raise ValueError(pairs[0])
        return v
    problem = _choice_problem(key, raw) or _format_problem(key, raw)
    if problem:
        raise ValueError(problem)
    return raw


def set_bot_setting(key: str, value: SettingValue) -> None:
    """Write one setting, whatever other processes write meanwhile. A guarded one
    waits for a BUY in progress to end; when that takes too long nothing is
    written and LockTimeoutError says so. Refused while config.json cannot be
    read: writing would drop every other stored setting."""
    _write(key, lambda: value)


def change_setting(key: str, raw: str) -> SettingValue:
    """set_bot_setting() from CLI text, checked against the settings stored at
    the moment of writing."""
    coerce_setting(key, raw)  # a typo is refused without waiting for a lock
    return _write(key, lambda: coerce_setting(key, raw))


def _write(key: str, value: Callable[[], SettingValue]) -> SettingValue:
    try:
        with (
            order_lock(SETTING_LOCK_WAIT) if is_guarded(key) else nullcontext(),
            config_lock(SETTING_LOCK_WAIT),
        ):
            return _store(key, value)
    except LockTimeoutError as e:
        raise LockTimeoutError(f"{key} was not changed: {e}. Try again") from e


def store_kill_setting(value: bool) -> None:
    """For `resume`, which already holds order.lock."""
    with config_lock(SETTING_LOCK_WAIT):
        _store("mandate.kill_switch", lambda: value)


def _store(key: str, value: Callable[[], SettingValue]) -> SettingValue:
    """Under config.lock. Atomic: the new file replaces the old one in a single
    rename, so a reader, or a crash, sees either the old file or the new one."""
    global _cache
    stored = _cache = _read()
    if stored.error:
        raise ValueError(
            f"{stored.error}. Fix or remove it first; new BUYs are refused until then"
        )
    v = value()
    write_atomic(_config_file(), json.dumps({**stored.values, key: v}, indent=2))
    _cache = None
    return v


def list_settings() -> list[dict[str, Any]]:
    stored = _load().values
    return [
        {"key": k, "value": stored.get(k, d), "isDefault": k not in stored}
        for k, d in DEFAULT_SETTINGS.items()
    ]


def reset_bot_config_cache() -> None:
    """Test hook."""
    global _cache
    _cache = None
