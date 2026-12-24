# TradingAgents

- Upstream: <https://github.com/TauricResearch/TradingAgents>
- Commit audited: `1d94c9c3a81567987d56b14b093f98fa995b71cd` (2026-12-13), version 1.0.3
- License: Apache-2.0
- Language / size: **TypeScript** (about 160 files) with a terminal UI
- Paper: arXiv 2412.20138

## What it actually is

The current repository is a TypeScript terminal app for **equity** research:
- agents `equity`, `macro`, `quant` and `risk` (`specs/agents/`);
- skills such as DCF valuation, earnings preview and review, filing review and
  sector review (`specs/skills/`).

The bull/bear researcher debate described in the paper is not in this
codebase. Nothing in it is about prediction markets.

## What pmbot already has

| Topic | pmbot |
|---|---|
| Research run producing a structured forecast | `research/` (`prompt.py`, `parse.py`, `types.py`) |
| Pre-event / eligibility gate | `research/eligibility.py` |
| Anchoring and odds-citation warnings | `research/anchoring.py` |
| Prompt and schema hashed per decision | `history/versions.py` |

## 1. What to learn

From the **paper**, not the code: split research into specialist roles whose
outputs are reconciled. For pmbot that means three roles:
- **Researcher:** probability and evidence.
- **Resolution analyst:** wording and resolution conditions.
- **Adversarial reviewer:** counter-evidence and invalidation.

## 2. What to implement (and where), v0.9

Planned in [`docs/roadmap/v0.9-research-roles.md`](../roadmap/v0.9-research-roles.md), which supersedes
this section where they differ: only the researcher produces a probability, the other two
roles return flags and counter-evidence, and a Python policy table (all display-only at first)
decides what, if anything, they change.


- The role prompts and their orchestration go in `research/`, in Python.
  `history/versions.py` must hash them, so every forecast records which
  prompts produced it.
- The combined result goes into the existing structured research output.
  The risk engine stays deterministic.

## 3. What to document

- No role prompts in `.claude/skills`. pmbot does not read that folder at
  runtime, it is not shipped with the package, and prompts there would escape
  the prompt hash.
- `AGENTS.md`: the roles and how their outputs are combined.

## 4. What not to import

All the code: TypeScript, equity data sources, and its terminal UI and agent
loop.

## 5. License and attribution

Apache-2.0. Nothing is planned to be copied. Cite the paper for the idea.

## 6. Already available in pmbot or its dependencies?

pmbot has the single-role pipeline and the prompt hash; the roles are new.

## Acceptance (v0.9)

- The forecast backtest can compare single-role and multi-role reports on the
  same markets.
- Every report records the prompt hash of each role.
