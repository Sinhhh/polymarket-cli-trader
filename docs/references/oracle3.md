# Oracle3

- Upstream: <https://github.com/YichengYang-Ethan/oracle3-prediction-market-agent>
- Commit audited: `aab8fd71bed86418ed446c4b40e2b390ecd91382` (2026-12-07), version 1.4.0
- License: Apache-2.0 for changes since 2026-02-28. Earlier parts are MIT:
  `ulab-uiuc/oracle3` and the bundled `coinjure` package. See `NOTICE`.
- Language / size: Python, about 250 files. Kalshi and Polymarket, MCP server
  (14 tools), 6 agent skills, paper and live engine.

## What it actually is

A prediction-market agent toolkit. The part relevant to pmbot is
`oracle3/arbitrage.py` (static no-arbitrage checks), together with
`oracle3/fees.py`.

**Relations** (`RELATIONS`):

| Relation | Bound | Basket |
|---|---|---|
| `implication` (A ⇒ B) | P(A) ≤ P(B) | NO A + YES B, pays ≥ 1 |
| `exclusivity` (at most one) | Σ P ≤ 1 | NO on all, pays ≥ n − 1 |
| `complement` (exactly one of two) | P(A) + P(B) = 1 | YES+YES or NO+NO, pays 1 |
| `same_event` (two venues) | P(A) = P(B) | YES A + NO B, pays 1 |
| `event_sum` (exactly one of n) | Σ P = 1 | YES on all (pays 1) or NO on all (pays n − 1) |

Each check returns candidate baskets with fees per leg and the edge after fees.

**What it does not do**, stated in its own docstring and `ASSUMPTIONS`:
- It does not verify resolution rules: every result is
  `conditional_on_relation`.
- It does not check order-book depth.
- It assumes every leg fills at the quoted top-of-book price for the full size.
- It does not model legging risk or the cost of capital locked until resolution.

The resolution "compatibility check" (`coinjure/matching/_resolution.py`)
matches keywords against a list of known sources.

## What pmbot already has

| Topic | pmbot |
|---|---|
| Events with their markets | `polymarket/public.py`, `events` command |
| Neg-risk flag | `PmMarket.neg_risk` |
| Depth-aware pricing | `trading/execution.py` book walk |
| Single-market research and edge | `research/`, `commands/analyze.py`, `commands/scan.py` |
| Multi-leg execution | none: `execute_order()` handles one order |

## Gaps it can help close

A read-only scanner that finds pricing inconsistencies across related markets.

## 1. What to learn

- The bounds and baskets in the table above.
- Fees per leg, and edge measured after fees.
- Every result marked as conditional on the relation.

## 2. What to implement (and where), v0.6

- An `arb/` package (or `research/relations.py`). It prices baskets with
  pmbot's **depth-aware** book walk, not with the top of the book, and with
  **the same** `trading/fees.py` as everything else. There is no second fee
  model.
- **Who decides a relation:**
  - *Structurally verified* relations are computed by Python from exchange
    metadata. These are YES/NO of one market (complement) and the outcomes of
    a `neg_risk` event (exclusive and exhaustive). Placeholder or "Other"
    outcomes, and outcomes added after the event was listed, need checking.
    Only these may be reported as arbitrage.
  - *Proposed* relations come from an LLM or a heuristic: implication,
    subset, and the same event worded differently. They depend on resolution
    wording that no rule engine can verify. They are reported apart, as
    unverified hypotheses, and never mixed into the arbitrage results.
- Read-only: no agent tool places a basket. Multi-leg execution would need
  `execute_order()` to support baskets first, which is a separate decision.

## 3. What to document

`.claude/skills/pmbot/references/`: how to read the scanner's output.
Verified and proposed relations are kept apart, and "net edge" assumes the
whole basket fills.

## 4. What not to import

- `same_event` across venues: pmbot trades Polymarket only.
- The keyword-based resolution check: it cannot prove two rules match.
- Top-of-book pricing.
- Its MCP server, engine and skills: pmbot has its own.

## 5. License and attribution

Apache-2.0 plus MIT portions. If any code is copied, `NOTICE` and both license
texts must be kept. The plan is to reimplement the arithmetic (short and
standard), so nothing is copied.

## 6. Already available in pmbot or its dependencies?

Partly: events, neg-risk metadata, the book walk, and (from v0.5) fees. The
relation checks and the scanner are new.

## Acceptance (v0.6)

- Tests for each structural relation on constructed books:
  - a violation is found at the right size, after fees and depth;
  - no false positive when depth runs out.
- Proposed relations never appear in the arbitrage list.
