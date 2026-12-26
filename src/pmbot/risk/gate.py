"""Six-check pre-execution gate (the Polymarket bot's five plus a sanity check). Every
check must pass before an AI-originated order may be placed.

    1. kelly         — sizing produced shares, within the per-position cap
    2. liquidity     — spread and 24h volume
    3. correlation   — open positions in the same category / same event
    4. concentration — total open positions
    5. drawdown      — latest snapshot below the max drawdown
    6. sanity        — the market is not near-certain, and the model's disagreement with
                       the market is not implausibly large (usually a model error, such as
                       a probability given for the wrong side of the question)
"""

from __future__ import annotations

import sqlite3
from dataclasses import asdict, dataclass
from typing import Any

from ..db.repo import get_latest_snapshot, get_open_positions, snapshot_mode
from ..polymarket.categories import OTHER
from ..polymarket.normalize import market_probability
from ..polymarket.types import PmMarket
from ..utils.bot_config import num_setting
from .kelly import KellyResult, get_spread


@dataclass
class RiskConfig:
    max_spread: float
    min_volume_24h: float
    max_per_category: float
    max_total_positions: float
    max_drawdown: float
    max_position_pct: float
    max_edge: float
    min_market_prob: float
    max_market_prob: float


@dataclass
class RiskCheck:
    name: str  # kelly | liquidity | correlation | concentration | drawdown | sanity
    passed: bool
    reason: str


@dataclass
class RiskGateResult:
    passed: bool
    checks: list[RiskCheck]

    def to_dict(self) -> dict[str, Any]:
        return {"passed": self.passed, "checks": [asdict(c) for c in self.checks]}


def risk_config_from_settings() -> RiskConfig:
    return RiskConfig(
        max_spread=num_setting("risk.max_spread"),
        min_volume_24h=num_setting("risk.min_volume_24h"),
        max_per_category=num_setting("risk.max_per_category"),
        max_total_positions=num_setting("risk.max_positions"),
        max_drawdown=num_setting("risk.max_drawdown"),
        max_position_pct=num_setting("risk.max_position_pct"),
        max_edge=num_setting("risk.max_edge"),
        min_market_prob=num_setting("risk.min_market_prob"),
        max_market_prob=num_setting("risk.max_market_prob"),
    )


def sanity_check(
    market_prob: float | None, model_prob: float | None, cfg: RiskConfig
) -> RiskCheck:
    if market_prob is None:
        return RiskCheck("sanity", False, "No market probability to compare against")
    if not cfg.min_market_prob <= market_prob <= cfg.max_market_prob:
        return RiskCheck(
            "sanity",
            False,
            f"Market is near-certain at {market_prob * 100:.1f}% (outside {cfg.min_market_prob * 100:g}–{cfg.max_market_prob * 100:g}%): no room for edge",
        )
    if model_prob is not None and abs(model_prob - market_prob) > cfg.max_edge:
        return RiskCheck(
            "sanity",
            False,
            f"Model {model_prob * 100:.0f}% vs market {market_prob * 100:.0f}% differs by more than {cfg.max_edge * 100:g}pp — "
            "most likely a model error (e.g. the probability of the wrong side). Re-check the report or run with --refresh",
        )
    return RiskCheck(
        "sanity",
        True,
        f"Market {market_prob * 100:.0f}% and model gap within {cfg.max_edge * 100:g}pp",
    )


def risk_gate(
    *,
    market: PmMarket,
    kelly: KellyResult,
    db: sqlite3.Connection,
    paper: bool | None = None,
    config: dict[str, Any] | None = None,
    model_prob: float | None = None,
) -> RiskGateResult:
    cfg = risk_config_from_settings()
    for k, v in (config or {}).items():
        setattr(cfg, k, v)
    checks: list[RiskCheck] = []

    max_dollars = kelly.bankroll * cfg.max_position_pct + 0.005
    kelly_ok = kelly.shares > 0 and kelly.dollars <= max_dollars
    if kelly.shares <= 0:
        reason = "Kelly produced 0 shares" + (
            f": {kelly.skipped_reason}" if kelly.skipped_reason else ""
        )
    elif not kelly_ok:
        reason = f"${kelly.dollars:.2f} exceeds {cfg.max_position_pct * 100:.0f}% of bankroll ${kelly.bankroll:.2f}"
    else:
        reason = f"{kelly.shares:g} {kelly.side.upper()} shares, ${kelly.dollars:.2f} within limits"
    checks.append(RiskCheck("kelly", kelly_ok, reason))

    spread = get_spread(market)
    spread_ok = spread <= cfg.max_spread
    vol_ok = market.volume_24h >= cfg.min_volume_24h
    if not spread_ok:
        reason = f"Spread ${spread:.3f} > max ${cfg.max_spread:.3f}"
    elif not vol_ok:
        reason = f"24h volume ${market.volume_24h:.0f} < min ${cfg.min_volume_24h:g}"
    else:
        reason = f"Spread ${spread:.3f}, 24h volume ${market.volume_24h:.0f} OK"
    checks.append(RiskCheck("liquidity", spread_ok and vol_ok, reason))

    open_ = get_open_positions(db, paper)
    category = market.category or OTHER
    same_category = sum(1 for p in open_ if (p["category"] or OTHER) == category)
    same_event = (
        sum(
            1
            for p in open_
            if p["event_id"] == market.event_id and p["market_id"] != market.id
        )
        if market.event_id
        else 0
    )
    # Neg-risk events are mutually exclusive outcomes: two legs in the same event
    # are one correlated bet, so they count against the cap together.
    neg_risk_clash = market.neg_risk and same_event >= 1
    correlated = same_category >= cfg.max_per_category or neg_risk_clash
    if neg_risk_clash:
        reason = "Already holding another outcome of this mutually-exclusive event"
    elif correlated:
        reason = f'Category "{category}" already has {same_category} open positions (max {cfg.max_per_category:g})'
    else:
        reason = f"Category concentration {same_category}/{cfg.max_per_category:g}"
    checks.append(RiskCheck("correlation", not correlated, reason))

    under = len(open_) < cfg.max_total_positions
    checks.append(
        RiskCheck(
            "concentration",
            under,
            f"{len(open_)} open positions {'<' if under else '>='} max {cfg.max_total_positions:g}",
        )
    )

    # paper=None (tests, callers without a mode) reads the live account, as before.
    snap = get_latest_snapshot(db, snapshot_mode(bool(paper)))
    dd = snap["drawdown_current"] if snap else None
    if dd is None:
        checks.append(
            RiskCheck("drawdown", True, "No risk snapshot yet — first trade allowed")
        )
    else:
        ok = dd < cfg.max_drawdown
        checks.append(
            RiskCheck(
                "drawdown",
                ok,
                f"Drawdown {dd * 100:.1f}% {'<' if ok else '>='} max {cfg.max_drawdown * 100:.0f}%",
            )
        )

    checks.append(sanity_check(market_probability(market), model_prob, cfg))

    return RiskGateResult(passed=all(c.passed for c in checks), checks=checks)
