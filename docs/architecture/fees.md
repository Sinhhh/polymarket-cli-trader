# Trading fees: SDK audit and how pmbot accounts for them

Audited against `polymarket-client` **0.24.0**, the version pinned by
`pyproject.toml` (`>=0.24,<0.25`). Source paths are relative to the installed
`polymarket/` package. The exchange's own documentation could not be reached
from the build environment; statements that rely on it are marked
**unverified**.

## 1. Where fee data lives in the SDK

| Data | Where | Public? |
|---|---|---|
| Per-market fee schedule | Gamma `Market.trading`: `fees_enabled: bool \| None`, `fee_type: str \| None`, `fee_schedule: FeeSchedule \| None` (`models/gamma/market.py`) | Yes: every Gamma market pmbot already reads |
| `FeeSchedule` | `rate: Decimal`, `exponent: int \| float`, `taker_only: bool`, `rebate_rate: Decimal` | Yes |
| CLOB market fee info | `PlatformFeeInfo(rate, exponent)` in `MarketInfo.fee_info`, parsed from `/clob-markets/{condition_id}` field `fd` (`r`, `e`); no `fd` means rate 0 (`_internal/actions/orders/market_data.py`) | **No**: internal only (`fetch_market_info` is used by the order metadata cache) |
| Rate on an executed trade | `ClobTrade.fee_rate_bps: Decimal` (required), `MakerOrder.fee_rate_bps: Decimal \| None` (`models/clob/account.py`) | Yes |
| Role on an executed trade | `ClobTrade.trader_side: "TAKER" \| "MAKER"`, `taker_order_id`, `maker_orders[].order_id` | Yes |
| Fee **amounts** | Only aggregates: `Position.entry_fees_usdc` per wallet position (Data API v2), `UserPnlPoint.fees_paid`, `maker_rebate`, `taker_rebate` per account (`models/data/portfolio.py`) | Yes |

**No SDK model reports the fee amount of an individual fill.**

## 2. The formula the SDK uses

`adjust_buy_amount_for_fees` (`_internal/actions/orders/market.py`), which
sizes a protected market BUY so that spend plus fee fits `max_spend`:

```
effective_rate = rate × (p × (1 − p)) ^ exponent
platform_fee   = shares × effective_rate          # (amount / price) × effective_rate
total_cost     = amount + platform_fee (+ builder fee)
```

So the fee is **in USDC, charged on top of the notional, proportional to the
share count**, and symmetric around p = 0.50.

## 3. Answers to the roadmap's questions

| Question | Answer | Basis |
|---|---|---|
| Where does `rate` come from per market? | Gamma `trading.fee_schedule.rate` (public), and CLOB `fd.r` (internal). Both are labelled the platform fee rate | SDK source |
| How does Gamma `fee_schedule` relate to CLOB `fee_info`? | Same parameters (`rate`, `exponent`) from two APIs. pmbot uses Gamma, the public one | SDK source. Equality is not assumed: before an AI BUY, pmbot reads the CLOB's `fd` and refuses on any difference (section 6) |
| What is `fee_rate_bps` on a trade? | A per-trade rate field, required on `ClobTrade`. Its relation to `fee_schedule.rate` (for example whether 0.02 shows as 200 bps) is not documented in the SDK | **Unverified**. pmbot stores it with each live fill for later checking but does not compute fees from it |
| Are makers charged? | `FeeSchedule.taker_only` says per market. Maker rebates exist (`rebate_rate`; account-level `maker_rebate`) | SDK source; the rebate rule per fill is **unverified** |
| Rounding | The SDK does not round the fee. Two references (Paper Trader, Oracle3) quote the exchange docs: 5 decimals per match, smallest fee 0.00001 | **Unverified** against the exchange |
| Fee in USDC or shares? | USDC, on top of the notional (buys); charged to the taker | SDK formula (buys); sells by symmetry, **unverified** |
| `exponent` in practice | `int \| float`; the published curve is 1 | **Unverified** values |

## 4. Decisions for pmbot

1. **One adapter, `trading/fees.py`.** It computes the fee of one match as
   `round(shares × rate × (p(1−p))^exponent, 5)`. A maker pays 0 when the
   schedule is `taker_only`; otherwise a maker is charged like a taker, which
   is conservative. Rebates are never credited (conservative, unverified).
2. **Fee parameters come from Gamma** (`PmMarket.fee`), parsed in
   `polymarket/normalize.py`:
   - `fees_enabled is False` → a known zero fee;
   - a `fee_schedule` → its parameters;
   - otherwise (enabled with no schedule, or nothing at all) → **unknown**.
   The parameters are stored on the `orders` row when the order is created
   (point in time), so a later `sync` prices fills with the schedule that
   applied to the order.
3. **Fee source per fill** (`fills.fee_source`):
   - `estimated`: computed by `trading/fees.py` from the order's schedule and
     the fill's role and price. Every fill v0.5 can price gets this source.
   - `actual`: reserved for an exchange-reported fee amount per fill. No SDK
     model provides one today, so v0.5 never writes it.
   - `unknown`: no schedule, or no role and no price. `fee` stays NULL; it is
     never written as 0.
   `fills.fee_detail` (JSON) keeps the inputs: role, rate, exponent, whether
   the role was assumed, and the trade's own `fee_rate_bps`.
4. **Role:**
   - Paper fills cross the book: taker.
   - Live fills booked from the post response at submission matched at once:
     taker.
   - Live fills booked by `sync` take the role of each trade leg: our order as
     `taker_order_id` → taker, listed in `maker_orders` → maker.
   - When `sync` cannot attribute the legs (`price_source = 'order_limit'`),
     the fill is priced as taker at the limit price, and the detail says the
     role was assumed.
5. **Accounting: fees are expensed when paid (cash basis).**
   - `positions.realized_pnl` and `trades.realized_pnl` stay **gross** (price
     P&L), as before.
   - Each fill's fee is added to `positions.fees` and to `trades.fee`.
   - Net realized P&L of a day = gross realized P&L − fees of that day's fills.
     A buy's fee counts on the day it is paid, not when the position closes.
     That is when the cash leaves, and it is the conservative choice for the
     daily-loss limit.
   - Paper cash subtracts paper fees.
   - Live cash comes from the wallet, which is already net.
6. **Unknown fees are disclosed, not guessed.** Totals sum the known fees and
   report how many fills had an unknown fee. The daily-loss check uses the
   known fees, and `mandate` shows the unknown count.
7. **Pre-v0.5 data** (schema v4 migration): existing fills and trades get
   `fee_source = 'unknown'`, and existing positions get `fees_unknown = 1`.
   History is not repriced.

## 5. To verify on a live account

- On a fee-charging market:
  - compare the `estimated` fees of a few fills with the wallet's
    `entry_fees_usdc`;
  - check whether the trade's `fee_rate_bps` equals `rate × 10 000`.
- Check whether a maker fill on a `taker_only = false` market is charged, and
  whether a rebate is paid.
- If the exchange starts reporting per-fill fee amounts, book them as `actual`.

## 6. Net Kelly: how sizing uses the fee

AI-originated buys are sized net of the taker fee (`risk/kelly.py`). Two
checks make that rest on the exchange's semantics rather than on this
document:

- **Formula vs the SDK.** `tests/test_net_kelly.py` drives the SDK's own
  `adjust_buy_amount_for_fees` (the market-buy path) over a grid of rates,
  exponents and prices and checks that `fees.fee_per_share` equals the
  effective rate per share the SDK applies, and that `fees.match_fee` of the
  shares bought matches the SDK's platform fee. A new SDK version that
  changes the formula fails this test.
- **Gamma vs CLOB at order time.** `polymarket/clob_fees.py` reads the CLOB
  market's `fd` through the SDK internal `fetch_platform_fee_info_sync` (the
  only use of it; the SDK is pinned `>=0.24,<0.25`). `ai_policy.check_ai_order`
  refuses an AI BUY when it differs from the Gamma schedule pmbot sized with
  or cannot be read. Two zero rates agree whatever their exponents.
  `pmbot fee-check` runs the same check (`check_fee_schedule`) over the top
  markets, read-only, to measure how many net Kelly can size.

There is no fallback: an unknown schedule sizes nothing, and a fixed haircut
on the gross size is never used. The Kelly backtest replays recorded
decisions, which carry no fee schedule, so it sizes gross (`fee=NO_FEES`).
Manual orders and AI sells are not affected.
