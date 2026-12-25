"""Shadow portfolio: every analyze decision that passes the risk gates, held as a
hypothetical position. No order is placed.

Why: `review --paper --record` only sees the positions someone chose to paper-buy,
so an exit study built on it measures that choice as much as the exit rule.
Shadow positions cover every gate-passing signal `analyze` (CLI or agent) produced.
They do not cover markets nobody analyzed, so a selection effect remains.

Rules:
- Opened from one DECISION event when the gates passed, the size is positive, it
  was sized on the CLOB book, and the evidence is not grade D (the same conditions
  under which `analyze` offers the trade).
- Sizing policy: the decision's own recommendation (multiplier × full-Kelly on the
  CLOB book, position cap, mandate caps), at the bankroll that decision used.
  The entry price is the recommended VWAP.
- One open shadow position per market: later passing decisions on the same
  market are not added while it is open.
- Closed by a verified RESOLUTION event (from `pmbot settle`); hold-to-resolution
  P&L = shares × (outcome − entry). Exit policies are scored later, from the
  REVIEW_OBSERVATION events `review --shadow --record` writes.
- Stored as SHADOW_OPEN events in audit_log: no schema change.
"""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from ..db.schema import resolution_payout
from ..utils.bot_config import bool_setting
from .store import RESOLUTION, SHADOW_OPEN, events, history_enabled, record_event_id
from .versions import version_info

if TYPE_CHECKING:
    from ..commands.analyze import AnalyzeData

SIZING_POLICY = "analyze recommendation: multiplier × full-Kelly on the CLOB book, risk.max_position_pct and mandate caps, at the decision's bankroll"


def shadow_enabled() -> bool:
    return history_enabled() and bool_setting("shadow.enabled")


def eligible(d: AnalyzeData) -> str | None:
    """Why this decision does not open a shadow position, or None if it does."""
    k = d.kelly
    if d.risk_gate is None or not d.risk_gate.passed:
        return "risk gates did not pass"
    if k is None or k.shares <= 0:
        return "no size"
    if k.pricing_source != "clob":
        return "not sized on the CLOB book"
    if d.edge is not None and d.edge.low_evidence:
        return "evidence grade D"
    return None


@dataclass
class ShadowPosition:
    id: int  # the SHADOW_OPEN event id
    opened_at: int
    market_id: str
    slug: str | None
    question: str | None
    side: str
    asset_id: str | None
    shares: float
    entry: float  # recommended VWAP
    cost: float
    report_id: int | None
    decision_event_id: int | None
    payout_yes: float | None = (
        None  # what a YES share paid; set once a verified RESOLUTION exists
    )
    resolved_at: int | None = None

    @property
    def open(self) -> bool:
        return self.payout_yes is None

    @property
    def pnl(self) -> float | None:
        """Hold-to-resolution P&L, gross of fees."""
        if self.payout_yes is None:
            return None
        paid = self.payout_yes if self.side == "yes" else 1 - self.payout_yes
        return self.shares * (paid - self.entry)

    def as_ledger_row(self) -> dict[str, Any]:
        """The shape review_position() reads from a ledger position."""
        return {
            "id": self.id,
            "market_id": self.market_id,
            "slug": self.slug,
            "question": self.question,
            "side": self.side,
            "asset_id": self.asset_id,
            "shares": self.shares,
            "avg_price": self.entry,
        }


def shadow_positions(db: sqlite3.Connection) -> list[ShadowPosition]:
    resolved: dict[str, dict[str, Any]] = {}
    for e in events(db, RESOLUTION):
        payout = resolution_payout(e["payload"])
        if e["market_id"] is not None and payout is not None:
            resolved.setdefault(
                e["market_id"],
                {"payout": payout, "at": e["timestamp"]},
            )
    out = []
    for e in events(db, SHADOW_OPEN):
        p = e["payload"]
        try:
            pos = ShadowPosition(
                id=e["id"],
                opened_at=int(p["opened_at"]),
                market_id=str(p["market_id"]),
                slug=p.get("slug"),
                question=p.get("question"),
                side=str(p["side"]),
                asset_id=p.get("asset_id"),
                shares=float(p["shares"]),
                entry=float(p["entry_vwap"]),
                cost=float(p["cost"]),
                report_id=p.get("report_id"),
                decision_event_id=p.get("decision_event_id"),
            )
        except (KeyError, TypeError, ValueError):
            continue  # a malformed event is skipped, never fatal
        r = resolved.get(pos.market_id)
        if r is not None:
            pos.payout_yes, pos.resolved_at = float(r["payout"]), int(r["at"])
        out.append(pos)
    return out


def open_shadow(
    db: sqlite3.Connection,
    d: AnalyzeData,
    *,
    decision_event_id: int | None,
    decision_at: int,
    source: str,
    paper: bool,
    snapshot_id: str | None,
) -> tuple[int | None, str | None]:
    """Open a shadow position for a passing decision. Returns (event id, error);
    (None, None) when the decision is not eligible or the market already has an
    open shadow position."""
    if eligible(d) is not None:
        return None, None
    m, k, r = d.market, d.kelly, d.report
    assert k is not None
    if any(p.open and p.market_id == m.id for p in shadow_positions(db)):
        return None, None
    asset = m.yes.asset_id if k.side == "yes" else m.no.asset_id
    payload: dict[str, Any] = {
        "opened_at": decision_at,
        "decision_event_id": decision_event_id,
        "decision_source": source,
        "decision_mode": "paper" if paper else "live",
        "market_id": m.id,
        "slug": m.slug,
        "question": m.question,
        "category": m.category,
        "end_date": m.end_date,
        "event_start": m.event_start,
        "timing": (d.timing or {}).get("status"),
        "side": k.side,
        "asset_id": asset,
        "shares": k.shares,
        "entry_vwap": k.entry_price,
        "limit_price": k.limit_price,
        "best_ask": k.best_ask,
        "gamma_ask": k.gamma_ask,
        "cost": k.dollars,
        "bankroll": k.bankroll,
        "multiplier": k.multiplier,
        "multiplier_reasons": list(k.multiplier_reasons),
        "full_kelly_shares": k.full_kelly_shares,
        "executable_edge": k.executable_edge,
        "conservative_edge": k.conservative_edge,
        "report_id": r.id,
        "model_prob": r.probability_yes,
        "p_low": r.probability_low,
        "p_high": r.probability_high,
        "snapshot_id": snapshot_id,
        "sizing_policy": SIZING_POLICY,
        "versions": version_info(),
    }
    return record_event_id(db, SHADOW_OPEN, m.id, payload)


@dataclass
class ShadowSummary:
    open: int
    open_cost: float
    resolved: int
    wins: int
    hold_pnl: float  # hold-to-resolution, resolved positions only
    resolved_cost: float

    @property
    def hold_roi(self) -> float | None:
        return self.hold_pnl / self.resolved_cost if self.resolved_cost > 0 else None

    def line(self) -> str:
        s = f"Shadow portfolio: {self.open} open (${self.open_cost:.2f} at entry), {self.resolved} resolved"
        if self.resolved:
            roi = (
                f", ROI {self.hold_roi * 100:+.1f}%"
                if self.hold_roi is not None
                else ""
            )
            s += f" — {self.wins} won, hold-to-resolution P&L ${self.hold_pnl:+.2f}{roi}, gross of fees"
        return s + "."


def summarize(positions: list[ShadowPosition]) -> ShadowSummary:
    open_ = [p for p in positions if p.open]
    done = [p for p in positions if not p.open]
    return ShadowSummary(
        open=len(open_),
        open_cost=sum(p.cost for p in open_),
        resolved=len(done),
        wins=sum(1 for p in done if (p.pnl or 0) > 0),
        hold_pnl=sum(p.pnl or 0.0 for p in done),
        resolved_cost=sum(p.cost for p in done),
    )
