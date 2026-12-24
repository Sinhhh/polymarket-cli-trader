"""The policy table: what a resolution flag or a counter-evidence item may
change (roadmap v0.9 §4). Deterministic Python, versioned and hashed into every
roles report.

Rules:
- An entry that is not in the table is display_only: recorded and shown, it
  changes no decision.
- Effects only tighten: they lower a Kelly multiplier, widen the plausible range
  used for sizing, or refuse AI sizing. Nothing here raises a size or removes a
  gate, and the probability is never touched.
- 0.9.0 ships with every entry display_only. Mapping an entry to a sizing
  effect is its own approved change, with its own tests, decided from data.

Before any entry is mapped to widen_range: it is only applied to the range width
checked by the Kelly multiplier (risk/kelly.kelly_multiplier_for). The
conservative edge still uses the report's own range ends; that must be widened
too (and tested) in the change that maps the first entry.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from typing import Literal

from .types import (
    COUNTER_KINDS,
    RESOLUTION_KINDS,
    SEVERITIES,
    STRENGTHS,
    PolicyEffectApplied,
    ResearchOutput,
    RolesRecord,
)

POLICY_VERSION = "v1"

Effect = Literal["display_only", "widen_range", "uncertain_multiplier", "no_ai_size"]
EFFECTS: tuple[Effect, ...] = (
    "display_only",
    "widen_range",
    "uncertain_multiplier",
    "no_ai_size",
)


@dataclass(frozen=True)
class PolicyEntry:
    effect: Effect = "display_only"
    widen_pp: float = (
        0.0  # widen_range only: percentage points added to the range width
    )


# (role, kind, severity-or-strength) → entry. Every combination is listed so the
# table says explicitly what each does; in 0.9.0 that is nothing.
POLICY: dict[tuple[str, str, str], PolicyEntry] = {
    **{
        ("resolution", k, s): PolicyEntry()
        for k in RESOLUTION_KINDS
        for s in SEVERITIES
    },
    **{("adversarial", k, s): PolicyEntry() for k in COUNTER_KINDS for s in STRENGTHS},
}


def policy_hash() -> str:
    table = {"|".join(k): [v.effect, v.widen_pp] for k, v in sorted(POLICY.items())}
    blob = json.dumps({"version": POLICY_VERSION, "table": table}, sort_keys=True)
    return hashlib.sha256(blob.encode()).hexdigest()[:12]


def _apply(
    role: Literal["resolution", "adversarial"], kind: str, level: str
) -> PolicyEffectApplied:
    entry = POLICY.get((role, kind, level))
    e = entry or PolicyEntry()
    return PolicyEffectApplied(
        role=role,
        kind=kind,
        level=level,
        effect=e.effect if e.effect in EFFECTS else "display_only",
        widen_pp=max(0.0, e.widen_pp) if e.effect == "widen_range" else 0.0,
        mapped=entry is not None,
    )


def policy_effects(record: RolesRecord) -> list[PolicyEffectApplied]:
    out: list[PolicyEffectApplied] = []
    if record.resolution:
        out += [
            _apply("resolution", f.kind, f.severity) for f in record.resolution.flags
        ]
    if record.adversarial:
        out += [
            _apply("adversarial", i.kind, i.strength) for i in record.adversarial.items
        ]
    return out


@dataclass
class SizingEffects:
    """What the policy does to sizing for one report. Each field can only
    tighten: more width, a forced uncertain multiplier, or no AI sizing."""

    extra_width: float = 0.0  # added to the plausible range width (fraction)
    uncertain_reasons: list[str] | None = None
    no_ai_size: list[str] | None = None


def _label(e: PolicyEffectApplied) -> str:
    return f"{e.role} {e.kind} ({e.level})"


def sizing_effects(report: ResearchOutput) -> SizingEffects:
    """Recomputed from the stored flags with the policy table of the running
    pmbot, the one that sizes now."""
    roles = report.roles
    if report.research_mode != "roles" or roles is None:
        return SizingEffects()
    effects = policy_effects(roles)
    return SizingEffects(
        extra_width=sum(e.widen_pp for e in effects if e.effect == "widen_range") / 100,
        uncertain_reasons=[
            _label(e) for e in effects if e.effect == "uncertain_multiplier"
        ],
        no_ai_size=[_label(e) for e in effects if e.effect == "no_ai_size"],
    )
