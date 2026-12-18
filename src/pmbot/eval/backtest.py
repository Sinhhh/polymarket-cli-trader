"""Backtest the model against the market using our own edge history:
 - resolved markets are scored against the outcome (YES = 1, NO = 0)
 - unresolved markets are marked to the current price
Flat-bet P&L buys one share on the side the edge favoured, at the market price
observed then, and is capital-weighted (sum pnl / sum capital)."""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass, field
from typing import Any

from ..db import now_sec
from ..db.repo import Row, edges_since
from .brier import Forecast, brier_score, skill_score, wilson


@dataclass
class BacktestSignal:
    market_id: str
    slug: str | None
    question: str | None
    model_prob: float
    market_prob: float
    edge: float
    side: str
    outcome: int | None
    now: float | None
    pnl: float | None  # per share
    capital: float


@dataclass
class BacktestResult:
    markets: int
    resolved: int
    unresolved: int
    brier_model: float | None
    brier_market: float | None
    skill: float | None
    hit_rate: float | None
    hit_rate_ci: tuple[float, float] | None
    flat_bet_pnl: float
    flat_bet_roi: float | None
    signals: list[BacktestSignal] = field(default_factory=list)


def _first_per_market(rows: list[Row]) -> list[Row]:
    """Use the FIRST edge recorded per market inside the window — what we knew then."""
    seen: dict[str, Row] = {}
    for r in rows:
        seen.setdefault(r["market_id"], r)
    return list(seen.values())


def run_backtest(
    db: sqlite3.Connection,
    *,
    days: float,
    min_edge: float,
    min_price: float,
    max_price: float,
    category: str | None = None,
    current_prices: dict[str, float] | None = None,
) -> BacktestResult:
    rows = [
        r
        for r in _first_per_market(edges_since(db, int(now_sec() - days * 86_400)))
        if (not category or (r["category"] or "").lower() == category.lower())
        and min_price <= r["market_prob"] <= max_price
    ]
    signals: list[BacktestSignal] = []
    model_f: list[Forecast] = []
    market_f: list[Forecast] = []
    for r in rows:
        outcome: int | None = r["resolved_outcome"]
        if outcome is not None:
            model_f.append(Forecast(r["model_prob"], outcome))
            market_f.append(Forecast(r["market_prob"], outcome))
        if abs(r["edge"]) < min_edge:
            continue
        side = "yes" if r["edge"] > 0 else "no"
        entry = r["market_prob"] if side == "yes" else 1 - r["market_prob"]
        now: Any = (
            outcome
            if outcome is not None
            else (current_prices or {}).get(r["market_id"])
        )
        exit_ = None if now is None else (now if side == "yes" else 1 - now)
        signals.append(
            BacktestSignal(
                market_id=r["market_id"],
                slug=r["slug"],
                question=r["question"],
                model_prob=r["model_prob"],
                market_prob=r["market_prob"],
                edge=r["edge"],
                side=side,
                outcome=outcome,
                now=now,
                pnl=None if exit_ is None else exit_ - entry,
                capital=entry,
            )
        )

    scored = [s for s in signals if s.pnl is not None]
    resolved_signals = [s for s in signals if s.outcome is not None]
    hits = sum(1 for s in resolved_signals if (s.side == "yes") == (s.outcome == 1))
    pnl = sum(s.pnl or 0 for s in scored)
    capital = sum(s.capital for s in scored)
    bm, bk = brier_score(model_f), brier_score(market_f)
    return BacktestResult(
        markets=len(rows),
        resolved=len(model_f),
        unresolved=len(rows) - len(model_f),
        brier_model=bm,
        brier_market=bk,
        skill=skill_score(bm, bk),
        hit_rate=hits / len(resolved_signals) if resolved_signals else None,
        hit_rate_ci=wilson(hits, len(resolved_signals)),
        flat_bet_pnl=pnl,
        flat_bet_roi=pnl / capital if capital > 0 else None,
        signals=signals,
    )
