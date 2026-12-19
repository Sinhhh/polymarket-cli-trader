# pmbot Workflow Overview

```
Intent ──► Runtime check ──► Discovery ──► Research ──► Size & validate ──► Confirm ──► Execute ──► Monitor
            (paper/live,      (search,      (analyze,    (Kelly, 6 gates,    (checklist)  (--yes)     (portfolio,
             keys, budget)     events)       edges)       exposure, book)                             orders, settle)
```

## 1. Discover

Start broad, then narrow to one market:

```bash
pmbot search "fed rate" --limit 20 --json        # open events, most traded first
pmbot search <event-slug> --json                 # the event's markets
pmbot events <event-slug> --json                 # outcome ladder + sum of YES prices
pmbot market <market-slug> --verbose --json      # card + resolution rules
```

A sum of YES prices far from 100% in `events` means the outcomes are not exclusive or the books are thin.

## 2. Research

Check what is already known before spending a run:

```bash
pmbot edges --min-edge 5 --json
pmbot alerts --json
```

Then research one market, or rank many:

```bash
pmbot analyze <market-slug> --paper --json
pmbot scan --limit 15 --min-edge 5 --category Sports --json
```

The research model never sees the market price; the edge is computed afterwards against the order book. Reports are cached with a TTL that shortens as the market nears its end date.

## 3. Read the Report

| Field | Use |
|---|---|
| `edge.model_prob` vs `edge.market_prob` | The edge and its sign (`signal`: underpriced or overpriced) |
| `edge.confidence`, `report.evidence_grade` | How much to trust it (D = mostly a prior) |
| `report.drivers`, `report.catalysts` | Why, and what could flip it before resolution |
| `risk_gate.checks` | Which of the six gates passed or failed |
| `report.probability_low/high`, `report.method_estimates` | How uncertain the estimate is, and whether the three methods agree |
| `report.invalidation` | What would make the estimate wrong — the thesis to watch |
| `kelly` | Side, shares, entry price; `multiplier` is 0.5 (half-Kelly) or 0.25 when the estimate is uncertain (`multiplier_reasons`) |

Decision matrix (a guide, never an order):

| Edge | Liquidity | Catalyst timing | Suggested action |
|---|---|---|---|
| ≥ 5pp, all gates pass | Good | Near-term | Trade the Kelly size |
| ≥ 5pp | Poor | Any | Trade small or pass |
| ≥ 5pp | Good | Far out | Partial size, revisit after catalysts |
| < 5pp | Any | Any | No trade (`kelly` gate fails) |
| > 30pp | Any | Any | Treat as a model error (`sanity` gate fails) |

## 4. Size and Validate

```bash
pmbot book <market-slug> --side <side> --limit 5 --json
pmbot portfolio --paper --json
pmbot mandate --json
```

Trade only if `risk_gate.passed` is true, the book can absorb the size near the entry price, and the position does not duplicate an existing one in the same neg-risk event.

## 5. Confirm and Execute

Apply `safety-checklist.md`. Paper:

```bash
pmbot buy <market-slug> <shares> <price> <side> --paper --yes --json
```

Live, only after explicit confirmation of the exact command:

```bash
pmbot buy <market-slug> <shares> <price> <side> --live --yes --json
```

## 6. Monitor and Learn

```bash
pmbot review --paper --json            # hold / exit / reassess per open position (free)
pmbot portfolio --paper --json
pmbot orders --json                    # live resting orders
pmbot settle                           # after markets resolve
pmbot calibration --paper              # is the model better than the market?
pmbot backtest --days 30 --min-edge 5
```

`review` never sells. An EXIT or REASSESS row carries a `suggested_command` (a marketable sell with an explicit `--paper`/`--live` and a slippage cap); treat it as a new sell order and run the safety checklist. It reviews positions in pmbot's local ledger only.

For exit-policy research, run `pmbot review --shadow --record`, which covers every gate-passing `analyze` signal, and `pmbot review --paper --record` for positions actually bought. Both record an observation per position and never trade. Shadow positions are hypothetical: never present their P&L as money made.

Measure forecast quality with `pmbot backtest --mode forecast --json`. Report `warnings` first: with few resolved markets, or a skill interval that includes zero, there is no evidence the model beats the market. Never present these scores as profit.

Close the loop: if calibration shows the model has no skill in a category, raise `risk.min_edge_threshold` or stop trading that category.
