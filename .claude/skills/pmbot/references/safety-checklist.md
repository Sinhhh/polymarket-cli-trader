# pmbot Safety Checklist

Apply this checklist before any command that can change trading state: `buy`, `sell`, `cancel`, `kill`, `resume`, `config <key> <value>`, `settle`, or `init`.

## Default Stance

Use read-only commands until the user explicitly asks for execution.

Prefer:
- `--paper` on every `buy`, `sell`, `analyze`, `portfolio` and `trades`, unless live was confirmed
- `--json` for automation and audit trails
- an explicit limit price and an explicit `yes` or `no` side
- `scan --dry-run`, `edges` and `alerts` over new research runs

Never:
- Print `.env` values, private keys, API keys or credential files
- Place a live order from model output alone
- Treat Kelly sizing or a passing risk gate as authorization to trade
- Run state-changing commands when the user asked only for a plan, review, analysis or example
- Add `--yes` to a live order before the user confirmed that exact command
- Run `pmbot approve --amount` or `--revoke`, or type its confirmation: suggest it, and let the user run it

## Paper or Live

pmbot uses the paper ledger by default. A command trades live only when:
- it has `--live`, or
- `PM_BOT_LIVE=true` is set with a usable private key, `PM_BOT_PAPER` is not `true`, and the command does not have `--paper`.

Before any order, state which of the two applies. If the user has not said "live", use `--paper`.

`cancel` and `orders` act on the live exchange whenever a private key is set (only `cancel --all --paper` skips it); paper orders fill immediately or not at all, so there is nothing to cancel.

## Live Trade Gate

Before running a live `pmbot buy` or `pmbot sell`, show all of this in plain text:

```
Market:        <question> (<slug>)
Action:        buy or sell
Side:          YES or NO
Shares:        <n>
Limit price:   $<0.01–0.99>
Mode:          LIVE
Est. cost:     $<shares × price> (buy) / proceeds (sell)
Maximum loss:  $<shares × price> for a buy
Thesis:        <one line: model vs market, evidence grade, gates>
Command:       pmbot buy <slug> <n> <price> <side> --live --yes --json
```

Then require an explicit confirmation, such as:

```
Yes, execute this live order:
pmbot buy <slug> <n> <price> <side> --live --yes --json
```

Anything less explicit means: run it with `--paper` instead, or stop.

## Price and Side Checks

- `0.42` and `42` both mean $0.42 = 42% implied probability. Prices must be between $0.01 and $0.99 and respect the market's tick size (shown by `pmbot market <ref>`).
- Order size must be at least the market's minimum order size.
- Always pass `yes` or `no` explicitly. Betting against an outcome means buying NO; there is no shorting.
- For NO, the price is the NO price (about 1 − YES price). Confirm the user understands which outcome pays.
- For sells, confirm the user holds that side (`pmbot portfolio`). Paper sells larger than the holding are rejected.
- Without a price the order is marketable, capped at the touch ± `--slippage` (default 2¢). Use it only when the user asked for immediate execution.

## Market and Data Freshness

Before execution, verify:
- The market is open, not closed or resolved, and its end date suits the strategy.
- The resolution rules are understood (`pmbot market <ref> --verbose`).
- The spread is acceptable for the size, and the book has enough depth (`pmbot book <ref> --side <side> --limit 5`).
- The research is fresh enough:
  - the market moved more than 5pp since the report → pmbot re-researches automatically; if `report.stale_reason` is set, the budget prevented it — refresh or wait;
  - a major news event or catalyst happened since the report → refresh;
  - the event is live (a match in progress) → research is unreliable; do not trade on it.

Refresh only with the user's agreement, since it spends a research run:

```bash
pmbot analyze <ref> --refresh --paper --json
```

## Sizing and Exposure

Before execution, state:
- the bankroll assumption (wallet balance, or `paper.bankroll` in paper mode)
- shares, cost and maximum loss
- the Kelly recommendation from `analyze`, and whether every risk gate passed
- existing exposure in the same category or the same neg-risk event (only one leg per neg-risk event is allowed)

Useful checks:

```bash
pmbot portfolio --paper --json
pmbot mandate --json
pmbot config risk.max_per_category
```

Risk warnings:
- Markets in the same neg-risk event are mutually exclusive; holding several is usually a duplicated bet.
- Markets on the same theme can be highly correlated even when the slugs differ.
- Half-Kelly does not protect against a wrong probability, stale data, or tail events.
- Thin books turn a theoretical edge into negative expected value after spread and slippage.
- An edge resting on evidence grade D is mostly a prior.

## pmbot's Own Guards

Every order passes pmbot's chokepoint, which enforces:
- the kill switch (`pmbot kill` / `pmbot resume`)
- the circuit breaker (daily loss limit, maximum drawdown)
- the mandate: `mandate.max_shares_per_order`, `mandate.max_notional_per_order`, `mandate.max_daily_loss`

If an order is rejected (`ORDER_REJECTED`), report the reason. Never split an order, change caps, or `resume` to get around it unless the user explicitly asks for that change.

## After Placing an Order

- Capture the order ID and status (matched, resting, or delayed).
- If resting: say when to cancel or revise, and check `pmbot orders --json`.
- Check `pmbot portfolio` (with `--paper` for paper orders).

## Cancellation

Before `pmbot cancel <order_id>`:
- Confirm the full order ID from `pmbot orders --json`; never act on a partial or guessed ID.
- Explain that cancelling is a live, state-changing action with no prompt.
- Ask for explicit confirmation.

## Watch Loops

`pmbot watch <ref>` and `pmbot watch --scan` run until interrupted. Start them only with a timeout or in the background, stop them yourself, and prefer `--dry-run` for `watch --scan` so it does not spend research runs.
