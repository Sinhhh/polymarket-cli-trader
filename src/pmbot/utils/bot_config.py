"""Runtime settings, persisted to ~/.polymarket-bot/config.json and edited with
`pmbot config <key> [value]`. Defaults mirror the Kalshi bot's, translated to
Polymarket units (dollars and 0–1 prices instead of cents)."""

from __future__ import annotations

import contextlib
import json
import math
import os
import re
import tempfile
from typing import Any

from .paths import app_path, ensure_app_home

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
    "risk.max_snapshot_age_seconds": 300,  # a risk snapshot older than this never approves a BUY
    "risk.wallet_index_lag_seconds": 300,  # live buys this recent count even if the wallet does not show them yet
    "orders.unknown_grace_seconds": 120,  # sync marks an unknown order rejected when the exchange has no trace of it after this
    "orders.max_sync_age_seconds": 600,  # a live BUY needs a clean sync at most this old
    "orders.auto_sync": True,  # a live BUY runs `sync` itself when the last one is too old or not clean
    "mandate.kill_switch": False,
    "mandate.max_shares_per_order": 500,
    "mandate.max_notional_per_order": 100,  # dollars at risk per order
    "mandate.max_daily_loss": 50,  # dollars of realized loss today
    "mandate.max_total_exposure": 500,  # dollars in open positions + open buy orders, per account
    "research.max_age_hours": 24,  # default cache TTL ceiling
    "research.effort": "high",
    "research.daily_limit": 50,  # research runs per UTC day (each run = LLM + web search spend)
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
}

# Settings that only make sense as a fraction in (0, 1]; `config set` rejects others.
FRACTION_SETTINGS = frozenset(
    {
        "risk.kelly_multiplier",
        "risk.kelly_multiplier_uncertain",
        "research.max_range_width",
        "research.max_method_spread",
        "review.min_hold_edge",
        "review.exit_edge_buffer",
        "risk.max_quote_gap",
    }
)

_TRUE = re.compile(r"(true|1|yes|on)", re.IGNORECASE)
_FALSE = re.compile(r"(false|0|no|off)", re.IGNORECASE)

_cache: dict[str, Any] | None = None
_load_error: str | None = None


def _config_file() -> Any:
    return app_path("config.json")


def _load() -> dict[str, Any]:
    """The stored settings. A file that cannot be read or parsed gives the
    defaults for reading AND records why (`config_problem()`): new exposure is
    refused until it is fixed, so a crash mid-write cannot silently release the
    kill switch or the user's risk limits."""
    global _cache, _load_error
    if _cache is not None:
        return _cache
    path = _config_file()
    _cache, _load_error = {}, None
    if path.exists():
        try:
            data = json.loads(path.read_text("utf-8"))
        except (OSError, ValueError) as e:
            _load_error = f"{path} cannot be read ({type(e).__name__}: {e})"
        else:
            if isinstance(data, dict):
                _cache = data
            else:
                _load_error = f"{path} cannot be read (not a JSON object)"
    return _cache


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
    return dict(_load())


def config_unreadable() -> bool:
    _load()
    return _load_error is not None


def config_problem() -> str | None:
    """Why the stored settings cannot be trusted, or None: config.json cannot be
    read, or a known setting is stored with the wrong type (it would otherwise
    fall back to its default without a word). Unknown keys are ignored."""
    stored = _load()
    if _load_error:
        return _load_error
    problems = [
        p
        for k, v in stored.items()
        if k in DEFAULT_SETTINGS and (p := _type_problem(k, v))
    ]
    if problems:
        return f"{_config_file()}: " + "; ".join(problems[:3])
    return None


def is_setting_key(key: str) -> bool:
    return key in DEFAULT_SETTINGS


def get_bot_setting(key: str) -> SettingValue:
    v = _load().get(key)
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
        if key in FRACTION_SETTINGS and not 0 < n <= 1:
            raise ValueError(f'{key} expects a fraction in (0, 1], got "{raw}"')
        return int(n) if n.is_integer() and isinstance(d, int) else n
    return raw


def set_bot_setting(key: str, value: SettingValue) -> None:
    """Write one setting. Atomic: the new file replaces the old one in a single
    rename, so a crash leaves either the old file or the new one, never half of
    it. Refused while config.json cannot be read: writing would drop every other
    stored setting."""
    global _cache
    stored = _load()
    if _load_error:
        raise ValueError(
            f"{_load_error}. Fix or remove it first; new BUYs are refused until then"
        )
    data = {**stored, key: value}
    ensure_app_home()
    path = _config_file()
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix="config.json.", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(json.dumps(data, indent=2))
            f.flush()
            os.fsync(f.fileno())
        os.chmod(tmp, 0o600)
        os.replace(tmp, path)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(tmp)
        raise
    _cache = data


def list_settings() -> list[dict[str, Any]]:
    stored = _load()
    return [
        {"key": k, "value": stored.get(k, d), "isDefault": k not in stored}
        for k, d in DEFAULT_SETTINGS.items()
    ]


def reset_bot_config_cache() -> None:
    """Test hook."""
    global _cache, _load_error
    _cache, _load_error = None, None
