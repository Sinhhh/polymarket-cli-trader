# TradeMemory Protocol

- Upstream: <https://github.com/mnemox-ai/tradememory-protocol>
- Commit audited: `cb599bd3614560435670a7afaee44d1bb62ec507` (2026-10-10), version 0.5.6
- License: MIT (`TERMS.md` adds terms of use: not financial advice)
- Language / size: Python (about 290 files), plus a TypeScript dashboard. MCP
  server (20 tools), MT5 connector, hosted deployment.

## What it actually is

A memory layer for trading agents built around **trades and P&L**: a journal,
"OWM" recall scoring, drift detectors (CUSUM, mSPRT), strategy validation and
an evolution engine. Its own `LIMITATIONS.md` is canonical:
- some detectors are validated;
- other parts are "research-stage, do not trust for alpha decisions";
- one validation phase is marked INVALID.

The point-in-time recall is in `owm/recall.py`:
- `compute_recency(..., as_of=)`;
- `eligible_memories(memories, as_of)`. It keeps a memory only if both its
  `timestamp` **and** its `available_at` (when the outcome became known) are
  on or before the cutoff.

## What pmbot already has

| Topic | pmbot |
|---|---|
| Forecast records | `research_reports`, `edge_history` |
| Outcomes, with the time they were observed | `RESOLUTION` events (`history/events.py`), `observed_at` kept apart from the market's close |
| Calibration, per-category skill | `eval/calibration.py`, `eval/forecast.py`, `eval/brier.py` |
| Versions of prompt, schema and settings per decision | `history/versions.py` |

pmbot's memory need is about **forecasts**: which kinds of markets and
catalysts the model gets wrong. TradeMemory models trades, so its data model
does not fit.

## 1. What to learn

- Every recall takes an `as_of`. A memory is eligible only if it was **made**
  and its **outcome was known** by then. These are two timestamps, not one.
- Recency decay as a ranking signal.

## 2. What to implement (and where), v0.7

- A recall over pmbot's own forecast history (for example
  `memory/recall.py`). Its `as_of` argument is required. It filters reports by
  creation time and outcomes by `observed_at`.
- A backtest replaying a past decision passes that decision's time as `as_of`.
- A test proves that no outcome observed after `as_of` can be returned.

## 3. What to document

- `.claude/skills/pmbot/references/`: how to read recalled history in a
  research summary.
- `AGENTS.md`: the point-in-time rule as an invariant.

## 4. What not to import

- The trade-centric data model, MT5 connector and hosted service.
- The evolution engine and drift detectors (research-stage by its own account).
- Any external memory store: pmbot keeps SQLite.

## 5. License and attribution

MIT. Nothing is planned to be copied.

## 6. Already available in pmbot or its dependencies?

The data and the timestamps are. The recall and its `as_of` filter are not.

## Acceptance (v0.7)

A replay test seeds one outcome observed after the replay time and asserts
that recall never returns it, including through categories and aggregates.

## Status (v0.8.0)

Implemented as `src/pmbot/memory/recall.py` (`recall(db, *, as_of=...)`) and
`pmbot memory`, in v0.8.0 rather than v0.7 (v0.7 became event intelligence).
The acceptance test above is `tests/test_memory.py::TestPointInTime::test_an_outcome_observed_after_as_of_never_reaches_recall`.
Recency weighting is used for ranking examples and one weighted bias only.
Nothing was copied.
