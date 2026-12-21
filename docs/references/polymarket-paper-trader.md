# Polymarket Paper Trader

- Upstream: <https://github.com/agent-next/polymarket-paper-trader>
- Commit audited: `55bb35b7956815c71f5fb58292b2d1e859abff05` (2026-10-15), version 0.4.13
- License: MIT
- Language / size: Python, about 140 files. It also contains a separate
  `benchmark/` package ("polymarket-benchmark"), a leaderboard client and
  server, and an MCP server.

## What it actually is

A paper-trading engine (`pm_trader/`) with:
- an order-book fill simulator (`orderbook.py`: `simulate_buy_fill`,
  `simulate_sell_fill`, FOK/FAK, `max_price`);
- fees;
- a backtester (`backtest.py`);
- a benchmark that scores LLMs on Polymarket decisions (`benchmark/`).

**Fees.** `orderbook.py` implements two formulas:
- `calculate_fee_schedule`: `fee = C × rate × p × (1 − p)`, rounded to 5
  decimals, summed per filled level. Its source is the `feeSchedule` of the
  Gamma API.
- `calculate_fee`: the legacy formula, `bps/10000 × min(p, 1 − p) × size`, with
  a 0.0001 minimum.

**The backtest is not an order-book replay.** `backtest.py` builds a
**synthetic** three-level book around each snapshot's midpoint
(`_build_synthetic_book`, fixed spread and depth) and sets the fee rate to
**0** (`engine.api.get_fee_rate = lambda token_id: 0`).

## What pmbot already has

| Topic | pmbot |
|---|---|
| Fill simulation on real books | `trading/execution.py` (`simulate_paper_fill`): walks the live book up to the limit or touch ± slippage; partial fills are recorded as `partial` |
| Shared book walk for analyze, review and paper fills | `trading/execution.py`, `commands/analyze.py` |
| Books recorded at decision time | `history/snapshots.py` |
| Fees | none: every figure is gross of fees (`fills.fee` is always NULL) |

pmbot's paper fills walk the **real** book. That is already more faithful than
the reference's backtest.

## Gaps it can help close

- Fee-aware paper fills and P&L.
- A cross-check for pmbot's fee arithmetic: the same inputs must give the same
  fee.

## 1. What to learn

- Fees are charged per match, so a fill across several levels sums one fee
  per level, each rounded.
- The rounding rule is 5 decimals.
- Buys and sells are charged on the share count `C`, not the notional.

## 2. What to implement (and where)

- In v0.5 pmbot builds **one** fee adapter, `trading/fees.py`, on the SDK's
  fee data (see question 6).
- This repository's `calculate_fee_schedule` is used only as an independent
  oracle in tests. The test values are written by hand from the formula; no
  code is copied.

## 3. What to document

`.claude/skills/pmbot/references/`: once fees land, a short note on what
"gross", "net", "estimated" and "actual" mean in pmbot's output.

## 4. What not to import

- The simulator: pmbot's is equivalent or better on real books.
- The backtester: synthetic books and zero fees would make results look better
  than reality.
- The leaderboard, MCP server and Kalshi adapter: out of scope.
- The legacy bps formula, unless the audit in v0.5 finds markets that still
  use it.

## 5. License and attribution

MIT: code may be copied if the copyright notice is kept. The plan copies none.

## 6. Already available in pmbot or its dependencies?

Yes, the fee model. `polymarket-client` 0.24 has:
- `FeeSchedule` (`rate`, `exponent`, `taker_only`, `rebate_rate`) and
  `fees_enabled` / `fee_type` on Gamma markets;
- `PlatformFeeInfo` (`rate`, `exponent`) in `MarketInfo.fee_info`;
- `adjust_buy_amount_for_fees`, which computes
  `rate × (p × (1 − p)) ^ exponent`;
- `fee_rate_bps` on `ClobTrade` and maker orders.

pmbot builds on these, not on a port.

## Acceptance (v0.5)

A test fixture computes fees with pmbot's adapter and checks it against
hand-computed values from the published formula: one level, several levels,
`p` near 0 and 1, a market with fees disabled, and maker vs taker.
