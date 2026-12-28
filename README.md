# Polymarket Trading Bot CLI

AI-powered Polymarket trading CLI that finds edge and executes trades — a Python port of [OctagonAI/kalshi-trading-bot-cli](https://github.com/OctagonAI/kalshi-trading-bot-cli) from Kalshi to Polymarket.

Runs deep fundamental research on every market — independent probability estimates, ranked price drivers, catalyst calendars — then computes edge as the spread between model probability and the live order book. Signals are sized using half-Kelly (quarter-Kelly when the estimate is uncertain) and filtered through a 6-gate risk engine, a circuit breaker and a hard mandate / kill switch before a dollar is risked.

Research runs on the LLM you choose: Claude (default `claude-sonnet-5-6`) with Anthropic's server-side web search or Tavily, or any OpenAI-compatible model plus Tavily. The model is never shown the market price, so its estimate stays independent.

> ⚠️ Prediction-market trading can lose money. Polymarket is not available in every jurisdiction — check that you are allowed to use it. Start in paper mode with a dedicated, small wallet. Nothing here is financial advice.

## Prerequisites

- **Python ≥ 3.11** (the bot uses the official `polymarket-client` SDK, which requires 3.11+)
  ```bash
  python3 --version
  ```
- One **LLM provider**: Claude via `ant auth login` or `ANTHROPIC_API_KEY`, or OpenAI / Google / xAI / Ollama. The setup wizard collects these on first run.
- Optional, for live trading: a **Polymarket** wallet private key (use a dedicated wallet with limited funds).
- Optional: a **Tavily** key for web research with non-Claude models.

## Quick Start

```bash
git clone https://github.com/Sinhhh/polymarket-cli-trader.git
cd polymarket-cli-trader
python3 -m venv .venv
.venv/bin/pip install -e .
.venv/bin/pmbot
```

The setup wizard runs automatically on first launch and walks you through API keys.

Prefer a global install? `pipx install .` from the clone, then run `pmbot` from anywhere.

> **Scripting and agent use** — for parallel invocations, `--json` consumers, or anything that pipes our output: call the installed `pmbot` binary directly. See [Scripting & Parallel Use](#scripting--parallel-use) below.

Research and paper trading need no wallet:

```bash
.venv/bin/pmbot search bitcoin
.venv/bin/pmbot analyze <market-slug-or-url> --paper
```

### Where things live

- **Config, research cache, SQLite DB, REPL history:** `~/.polymarket-bot/` (override with `PM_BOT_HOME`)
- **Order-book snapshots for backtesting:** `~/.polymarket-bot/snapshots/YYYY-MM-DD.jsonl` (one file per UTC day, mode 0600)
- **API keys (`.env`):** `~/.polymarket-bot/.env` — written by the setup wizard with mode 0600. A `.env` in the current directory takes precedence (handy for dev).
- **First run** with no `.env` triggers the setup wizard automatically.

### Updating

From your clone:

```bash
git pull
.venv/bin/pip install -e .          # picks up new dependencies
```

If you installed with pipx:

```bash
pipx install --force .              # reinstall from the updated clone
```

Check your installed version with `pmbot --version`.

## Example Session

```text
$ pmbot

Polymarket Trading Bot CLI
model claude-sonnet-5-6 · PAPER mode · type "help" for commands, or just ask a question. Ctrl+D to exit.

> search bitcoin --limit 2

Events matching "bitcoin" — 2 shown

┌──────────────────────────────────────────────┬──────────────────────────────────────────┬──────┬───────┬─────────┬────────┬──────────┬────────────┐
│ Event slug                                   │ Title                                    │ Mkts │ Lead* │ 24h Vol │    Liq │ Category │ Ends       │
├──────────────────────────────────────────────┼──────────────────────────────────────────┼──────┼───────┼─────────┼────────┼──────────┼────────────┤
│ bitcoin-above-on-december-18-2026            │ Bitcoin above ___ on December 18?        │   11 │    0% │  712.8k │ 479.5k │ Bitcoin  │ 2026-12-18 │
│ what-price-will-bitcoin-hit-in-december-2026 │ What price will Bitcoin hit in December? │   46 │   10% │  676.4k │   2.1M │ Bitcoin  │ 2027-01-01 │
└──────────────────────────────────────────────┴──────────────────────────────────────────┴──────┴───────┴─────────┴────────┴──────────┴────────────┘

* YES probability of the event's most-traded open market.
Drill in: search <event-slug>   ·   Analyze: analyze <slug|url>

> book cfb-uconn-flatl-2026-12-18-total-67pt5 --limit 3

UConn vs. Florida Atlantic: O/U 67.5 — YES book
Best bid $0.21 · best ask $0.22 · mid $0.21 · spread $0.010

┌──────────┬───────┬───────┬──────────┐
│ Bid size │   Bid │   Ask │ Ask size │
├──────────┼───────┼───────┼──────────┤
│   892.49 │ $0.21 │ $0.22 │  1835.00 │
│  4360.52 │ $0.20 │ $0.23 │   945.12 │
│  2834.29 │ $0.19 │ $0.24 │  4172.06 │
└──────────┴───────┴───────┴──────────┘

> analyze cs2-b8-hotu-2026-12-19 --paper

  Research Report — Counter-Strike: B8 vs HOTU (BO3) - DraculaN Playoffs
  ──────────────────────────────────────────────────────────────────────
  Model probability   50.0% (range 40–60%)  (anthropic/claude-haiku-5-5, low confidence, evidence D)
  Market price        40.5%
  Edge                +9.5pp  (high · underpriced)
  ⚠ Evidence grade D: the estimate is mostly a prior — treat this edge as weak.
  ⚠ Edge does not hold at the unfavourable end of the range (conservative edge -1.0pp) — not a robust trade.
  Report              fresh · liquidity Excellent
  ...
  Estimates by method
  • base rate       50%  Prior: a coin-flip for an unranked BO3 with no known favourite. ...
  • decomposition   50%  Conditions: (1) the match is played in the window ...; (2) B8 wins a played BO3. ...
  • evidence        50%  Starting from the 50% prior, no specific recent evidence was found, so no likelihood ratio ...

  Would change my mind
  • Verified results or rosters show one team is clearly stronger ...
  • A tournament-administrator or hltv.org report shows B8 or HOTU was forfeited, disqualified, or replaced ...
  ...
  Kelly sizing  (bankroll $995.10 · paper)
  Multiplier: quarter-Kelly (low confidence, evidence D)
  Recommended: 92.55 YES shares at $0.41 = $37.95  (raw f*=15.3% × 0.25 = 3.81%)
  Risk gates: ✓ kelly  ✓ liquidity  ✓ correlation  ✓ concentration  ✓ drawdown  ✓ sanity

> buy cfb-uconn-flatl-2026-12-18-total-67pt5 5 no --paper --yes

✓ [PAPER] BUY 5 NO @ $0.790 — matched
  Order ID: paper-1797613540-e4ef9b

> portfolio --paper

Paper portfolio
┌──────────────────────────────────────┬──────┬────────┬───────┬───────┬────────┬───────┐
│ Market                               │ Side │ Shares │ Entry │   Now │    P&L │ Model │
├──────────────────────────────────────┼──────┼────────┼───────┼───────┼────────┼───────┤
│ UConn vs. Florida Atlantic: O/U 67.5 │ NO   │   5.00 │ $0.79 │ $0.78 │ -$0.05 │    -- │
└──────────────────────────────────────┴──────┴────────┴───────┴───────┴────────┴───────┘
Cash: $996.05 · Positions (MTM): $3.90 · Equity: $999.95 · Settled: 0 (realized +$0.00)

> review --paper

Position review (paper) — 1 open
┌────────────────────────┬──────┬────────┬───────┬──────────┬───────┬──────────┬───────────────┬─────────┬──────────────────────────────────────┐
│ Market                 │ Side │ Shares │ Entry │ Best bid │  VWAP │ Est. P&L │ Model (range) │ Action  │ Why                                  │
├────────────────────────┼──────┼────────┼───────┼──────────┼───────┼──────────┼───────────────┼─────────┼──────────────────────────────────────┤
│ cs2-b8-hotu-2026-12-19 │ YES  │     10 │ $0.49 │    $0.47 │ $0.47 │   -$0.20 │   50% (40–60) │ WATCH ⚠ │ expected end in 5h; +3.0pp for hold… │
└────────────────────────┴──────┴────────┴───────┴──────────┴───────┴──────────┴───────────────┴─────────┴──────────────────────────────────────┘
Positions from pmbot's local ledger only, not every position in the wallet.
Prices are an order-book snapshot; `review` also shows a Net column, the sale price after the taker fee, and judges holding against that. A fill is not guaranteed. Fees of fills already made are in the ledger: see [Fees](#fees).
```

## Commands

| Command | Description |
|---------|-------------|
| `search [query\|event-slug\|url]` | Find **events** by keyword (open events, most-traded first). `search <event-slug>` drills into that event's markets; no query lists top markets by 24h volume. A truncated slug (`…`) or slug prefix resolves when it matches one event |
| `events [event-slug\|url]` | Top events (`--tag <slug>` to filter), or one event's outcome ladder with the sum of YES prices |
| `market <ref>` | One market's detail card: prices, spread, liquidity grade, tick size, minimum order size, end date (`--verbose` adds resolution text) |
| `book <ref> [--side yes\|no]` | Order book depth for one outcome, best levels first |
| `history <ref> [1h\|6h\|1d\|1w\|1m\|max]` | YES price history as a sparkline |
| `analyze <ref>` | Deep research → independent probability with a plausible range and three method estimates → edge vs. market → half- or quarter-Kelly size → 6 risk gates. Offers to place the trade when every gate passes. `--refresh` forces a new research run |
| `scan` | Research the most active markets and rank them by edge; raises alerts above `alerts.min_edge`. `--dry-run` uses cached research only (free); a cached report that expired or whose market moved since is shown marked `stale`, with no alert |
| `arb-scan [event]` | Research only: across the outcomes of neg-risk events (top `--limit` by 24h volume, default 50, or one event), price the YES-on-all and NO-on-all baskets on the real books, net of fees, and say which events are structurally verified. Never places an order. `--interval S` repeats it every S seconds (≥ 30) until Ctrl+C. See [Event Baskets](#event-baskets) |
| `arb-report` | How long recorded basket candidates lasted, from past `arb-scan` runs: episodes, lasted at least, gone within, how each ended. Metrics only. `--days N` (default 7), `--limit N` episodes listed |
| `edges` | Latest stored edge per market (no research, no cost) |
| `watch <ref>` | Live order-book ticker for one market |
| `watch --scan` | Recurring edge scan every `--interval` minutes |
| `alerts` | Edges above `alerts.min_edge` raised by scans, each classified after the estimated taker fee: `edge after fees`, `fees eat it` (below the threshold net of fees) or `fee unknown` |
| `buy <ref> <shares> [price] [yes\|no]` | Buy shares. With a price: limit order (`0.42` or `42` = 42¢). Without: marketable order capped at touch + slippage (default 2¢) |
| `sell <ref> <shares> [price] [yes\|no]` | Sell shares you hold (paper sells are limited to held shares) |
| `cancel <order_id>` / `cancel --all` | Cancel one resting order, or every open order on the account (live only) |
| `orders` | Open (resting) orders on the exchange |
| `notify` | Which alert channels of the runtime are set up. `--test` sends one message on each (see [Unattended operation](#unattended-operation)) |
| `fee-check` | Read-only: for the top N tradable markets by 24h volume (`--limit`, default 50, max 200), whether the Gamma fee schedule pmbot sizes with matches the exchange's own (CLOB) fee parameters — the same check that runs before every AI buy. Only matching markets can be bought by `analyze` or the agent. See [Net Kelly](#net-kelly) |
| `approve` | What the exchange's contracts may take from your live wallet. Changes nothing without `--amount` or `--revoke`. See [Spending allowance](#spending-allowance) |
| `execution` | Execution quality: how orders filled against the book they were placed on — slippage vs mid, touch, the pre-trade estimate and the bound, fill rate, fees — per mode and order source, and for live orders the paper estimate vs the real immediate and later fills. Metrics only. `--days N` (default 30), `--limit N` recent orders listed |
| `sync` | Reconcile live orders, fills and wallet positions with the exchange: books fills of resting and partially filled orders, resolves orders whose submission timed out, imports wallet positions opened outside pmbot (`--paper`: nothing to do) |
| `portfolio` | Balance, positions, P&L, drawdown, circuit breaker, mandate (`--paper` for the paper account; aliases `status`, `positions`) |
| `review` | For each open position in the local ledger: hold, exit, reassess, refresh or settle, from the model's value for the side held vs. what the bids pay now (order-book VWAP). Free by default (cached reports); `--refresh` researches missing or stale reports. Never places an order — EXIT/REASSESS print a suggested `sell`. `--record` keeps a shadow observation per position for later exit-policy backtests. `--shadow` reviews the shadow portfolio instead of the ledger |
| `trades` | Local trade ledger: executed fills only (an unfilled or resting order is an order, not a trade) |
| `settle` | Sync resolutions: settle local/paper positions at the payout the exchange has verified, label edge history with outcomes, and record verified outcomes of every forecast market (see [Settlement](#settlement)) |
| `calibration` | Brier scores and per-category skill vs the market, from settled positions (reliability buckets included) |
| `memory [market]` | Point-in-time forecast memory: how pmbot's own resolved research forecasts scored (Brier, skill vs the market at the time, bias), in one category (`--category`, or the market's own), as of a time (`--as-of`, default now). Read-only. See [Forecast Memory](#forecast-memory) |
| `backtest` | Score this bot's own records. Default `--mode signals`: recorded edges, resolved vs. outcome (open ones marked to market, reported apart). `--mode forecast`: each research report as a forecast — Brier, log loss, model vs. market, calibration. `--mode kelly`: sizing policies replayed on the recorded decisions and books. `--mode exits`: exit rules vs. holding, on recorded review observations. `--mode ab`: `research.mode` roles vs. single on paired forecasts (see [Research roles](#research-roles)) |
| `run` | The paper runtime: `run --paper` runs one cycle (reconcile, settle, held refresh, review --record, exits, scan, entries) and exits, for cron or a systemd timer. With `autonomy.paper` on it also opens and closes **paper** positions (exits, entries); it never places a live order. `run --status` shows its heartbeat (see [Paper runtime](#paper-runtime)) |
| `evidence` | Progress of the evidence epoch: events entered, days, possible read dates; never a result. `--read` makes the one read of the approved plan once it is due, and shows the same result after that. See [Reading the evidence](#reading-the-evidence) |
| `mandate` / `kill [reason]` / `resume` | Hard trading caps (per-order shares/notional, daily realized loss, total exposure) enforced at order placement, plus a kill switch that refuses new exposure (buys) while sells and cancels still work. `kill` says whether it is confirmed (`confirmed` in `--json`) |
| `config [key] [value]` | List, read or change runtime settings. Every numeric setting has a valid range (fractions in (0, 1], counts as whole numbers, money and times positive): an out-of-range value is refused |
| `chat` | Conversational agent with market, research, portfolio and approval-gated trading tools (also the default with no command; alias `ask`) |
| `init` | Launch the setup wizard (`setup` inside the REPL) |
| `help [command]` | Detailed help for a command |

`<ref>` is a market slug, a polymarket.com URL, a condition ID or a numeric market ID. An event slug resolves to the event's most liquid open market.

Learning-loop examples:

```bash
pmbot settle                             # settle resolved positions, label edge history
pmbot calibration --paper                # Brier/skill per category from settled paper positions
pmbot memory --category Sports           # what past resolved Sports forecasts say
pmbot memory --category Sports --as-of 2026-06-01  # the same, as it was known then
pmbot execution --live --days 7          # slippage and fill rate of the last week's live orders
pmbot notify --test                       # one message on each alert channel
pmbot fee-check --limit 100              # how many top markets net Kelly can size (Gamma fee = CLOB fee)
pmbot approve                            # what the exchange may take from your live wallet
pmbot backtest --days 30 --min-edge 5    # score edges recorded in the last 30 days
pmbot backtest --export results.csv      # per-market detail
pmbot backtest --mode forecast --days 180  # forecast quality of every research report
pmbot backtest --mode kelly                # how each sizing policy would have grown one bankroll
pmbot backtest --mode exits                # exit rules vs. holding to resolution
pmbot backtest --mode ab                   # research roles vs. single on paired forecasts
pmbot backtest --mode ab --record          # the monthly fixed read (only these count, §9.7)
pmbot run --paper                          # one paper-runtime cycle (cron it); paper orders only with autonomy.paper on
pmbot run --status                         # last runs, missed or crashed ones, research used today
pmbot evidence                             # progress of the evidence epoch, no result
pmbot review --paper --record            # shadow review: record hold/exit observations, no orders
pmbot review --shadow --record           # the same for every gate-passing analyze signal
```

### Flags

| Flag | Description |
|------|-------------|
| `--json` | JSON output for scripts and agents |
| `--refresh` | Force a fresh research run (analyze) |
| `--paper` / `--live` | Use the paper ledger / trade live for this command. Paper is the default: live needs `--live`, or `PM_BOT_LIVE=true` with a usable private key (`PM_BOT_PAPER=true` still wins) |
| `--yes`, `-y` | Skip confirmation prompts (required for orders in `--json` mode) |
| `--verbose` | Verbose output (market description, performance in portfolio) |
| `--dry-run` | Cached research only — no new research runs (scan, watch --scan) |
| `--scan` | Run the recurring edge scan (watch) |
| `--limit <n>` | Max results to show (search default 20) |
| `--min-edge <pp>` | Minimum edge in percentage points (scan, edges, backtest) |
| `--min-liquidity <usd>` | Liquidity floor (search without a query, scan) |
| `--min-price <c>` / `--max-price <c>` | Price band in cents (backtest, default 5–95) |
| `--days <n>` | Lookback period in days (backtest, default 15; 180 with `--mode forecast`, `kelly` or `exits`) |
| `--mode signals\|forecast\|kelly\|exits\|ab` | What `backtest` scores: recorded edges (default), research reports as forecasts, sizing policies on recorded decisions, exit rules on recorded review observations, or the two research modes on paired forecasts |
| `--all` | Cancel every open order on the account (cancel) |
| `--record` | Record one shadow observation per position (review); keep this run as a fixed read (`backtest --mode ab`) |
| `--shadow` | Review the shadow portfolio instead of the ledger (review) |
| `--status` | Show the paper runtime's heartbeat; start nothing (run) |
| `--test` | `notify`: send one message on each channel |
| `--read` | Make the one read of the evidence plan, or show it again (evidence) |
| `--revoke` | Take every allowance away (approve) |
| `--closing-within <d>` | Only markets ending within D days (search without a query, scan) |
| `--interval <n>` | Seconds between ticks (watch, default 10), minutes between scans (watch --scan), or seconds between scans (arb-scan, at least 30), or minutes between cycles (run --paper, at least 15) |
| `--category <cat>` | Filter by category or tag (search, scan, backtest, memory) |
| `--as-of <time>` | memory: an ISO date/date-time (UTC when no zone) or epoch seconds; default now |
| `--amount <usd>` | Dollars of pUSD each of the three exchange contracts may take; replaces the old amount (approve) |
| `--tag <slug>` | Filter events by tag (events) |
| `--side yes\|no` | Outcome side (book, buy, sell) |
| `--price <c>` | Limit price, as an alternative to the positional price (buy, sell) |
| `--slippage <c>` | Slippage cap for marketable orders (buy, sell; default 2¢) |
| `--model <id>` | LLM for research and chat, e.g. `claude-sonnet-5-6`, `gpt-…`, `ollama:llama3` |
| `--export <path>` | Export CSV (backtest: per market; `--mode forecast`: per forecast; `--mode kelly`: per bet and policy; `--mode exits`: per position and rule; `--mode ab`: per pair) |
| `--version`, `-v` / `--help`, `-h` | Print the version / the help overview |

### Discovery & Research

`search`, `events`, `market`, `book` and `history` read Polymarket's public APIs through the official `polymarket-client` SDK — no keys needed. `analyze` and `scan` add LLM research: each run is cached in SQLite with a TTL that shrinks as the market nears its end date — and is re-researched early once the market moves more than `research.max_price_move` (5pp) — and runs are capped per day by `research.daily_limit`.

```bash
# Events matching free text, then one event's markets
pmbot search crypto
pmbot search what-price-will-bitcoin-hit-in-december-2026

# Top markets by 24h volume, ending within a week, with a liquidity floor
pmbot search --closing-within 7 --min-liquidity 10000 --limit 20

# One event's outcome ladder (multi-outcome markets)
pmbot events bitcoin-above-on-december-18-2026
pmbot events --tag esports --limit 10

# Market detail, order book, price history
pmbot market cfb-uconn-flatl-2026-12-18-total-67pt5 --verbose
pmbot book cfb-uconn-flatl-2026-12-18-total-67pt5 --side no --limit 5
pmbot history cfb-uconn-flatl-2026-12-18-total-67pt5 1w

# Research one market; rank the most active markets by edge
pmbot analyze https://polymarket.com/event/<event-slug>/<market-slug> --paper
pmbot scan --limit 15 --min-edge 5 --category Sports
pmbot scan --dry-run                     # re-rank cached research only (free)
pmbot arb-scan --limit 100               # basket prices across neg-risk outcomes (no research, no orders)
pmbot arb-scan fed-decision-in-march-2027  # one event
pmbot arb-scan --interval 60             # rescan every minute until Ctrl+C (recorded)
pmbot arb-report --days 7                # how long candidates lasted
pmbot edges --min-edge 5                 # stored edges, no research
```

### Event Baskets

`pmbot arb-scan` looks across the outcomes of one event instead of at a single market. It needs no LLM and never places, previews or sizes an order.

- **Structural only.** An event is *verified* when exactly one of its outcomes must resolve YES: a neg-risk event that is **not augmented** (an augmented event can hold placeholder or "Other" outcomes and gain new ones), every outcome open, active and accepting orders, no resolution in progress, and not a cumulative ("by date") event. Every other event is listed with the reason and not priced. Nothing is inferred from similar wording.
- **Baskets without CTF operations**, bought as a taker and held to resolution: **YES on every outcome** pays exactly $1 per basket; **NO on every outcome** pays exactly $(n − 1).
- **Priced on the books, not the touch.** Every leg holds the same number of shares. Baskets are added while the summed marginal ask plus taker fee is below the payoff; that size is then priced with the same book walk and per-match fees as paper fills. "Touch" columns show the best asks only, for comparison.
- **Fees verified, or no size.** Each leg's Gamma fee schedule is checked against the CLOB's (as in [Net Kelly](#net-kelly)). An unverified leg, or an event whose `negRiskFeeBips` is set (its meaning is not audited), leaves the basket unsized: never priced gross.
- **Reported:** size, cost, profit, profit per basket, whether a book ran out (`depth`), whether the size is below an outcome's minimum order, **leg risk** (the worst P&L if one leg does not fill), days to the latest end date and a simple yearly return. Resolution risks (50-50 or disputed resolutions, different end dates) are in `--json`.
- **Recommendation:** `monitor` (a positive net edge on the current books) or `reject`. Prices are a REST snapshot and faster traders take most gaps within seconds, so `monitor` is a candidate to watch, not a fill. Each scan is recorded (`ARB_SCAN`); `arb-report` measures how long candidates last (below). There is no paper trading of baskets.

**Persistence.** A positive edge on one snapshot is not an opportunity until it is shown to last. `pmbot arb-scan --interval 60` rescans every minute until Ctrl+C and records every scan; `pmbot arb-report` then lists the **episodes**: runs of consecutive scans in which a verified event's basket showed a positive net profit.

- **Lasted at least:** last − first positive scan. An episode seen in one scan lasted at least 0 s: it lived somewhere between 0 and the next scan.
- **Gone within:** the time to the next scan of that event without the edge. **End:** `gone`, `open` (still in the latest scan) or `unobserved` (the event left the scanned set or stopped being verified).
- **Resolution:** the median time between scans, shown in the report. Nothing shorter can be measured, so run scans close together (each scan makes dozens of API calls, hence the 30 s minimum).
- Profit is what the books showed. Nothing is traded or simulated, and a long-lasting episode still says nothing about whether a fill would have happened.

### Pre-Event Gate

Research runs with web search, so once a match has started or a result has been proposed the search may already show the outcome. Before any research run, and before `analyze` reuses a cached report, pmbot classifies the market's timing:

| Status | When | Research and sizing |
|---|---|---|
| `RESOLVED` / `CLOSED` | the market is closed | blocked |
| `RESULT_PENDING` | a UMA result is requested, proposed or disputed | blocked |
| `POST_END` | the scheduled end has passed | blocked |
| `IN_PLAY` | the event has started (`sports.game_start_time`) | blocked |
| `PRE_EVENT` | the event starts later | allowed |
| `OPEN_WINDOW` | no event start published, scheduled end ahead | allowed |
| `TIMING_UNKNOWN` | neither time known | allowed, with a warning |

- **Where it applies:** `analyze` and the agent's `analyze_market` fail with `RESEARCH_BLOCKED`, and `--refresh` does not bypass it. `scan` skips such markets before research and records no edge for them.
- **`review`:** still shows hold/exit for an in-play position, from the report made earlier. `--refresh` skips it, and the reason starts with `research blocked`.
- **Times are not interchangeable:**
  - event start: published for sports markets only;
  - scheduled end;
  - actual close.

  A market's `start_date` is when the market was created, and is not used.
- **Not covered:** an `OPEN_WINDOW` market ("will X happen by <date>") can have its event happen before the scheduled end. pmbot cannot see that, so a market that already moved to near-certainty is caught only by the 3–97% sanity gate.

### Risk Gates

Every AI-originated trade (`analyze`, the chat agent) must pass all six checks in `src/pmbot/risk/gate.py`:

1. **Kelly** — sized on the **CLOB order books** of both outcome tokens, fetched just before the decision, **net of the estimated taker fee** (see [Net Kelly](#net-kelly)). The side is the one with the larger net edge at its best ask. YES buys walk the YES asks and NO buys walk the NO asks.
   - **Full-Kelly count:** the share count that maximizes expected log wealth over the real book, solved level by level with no iteration. On a single-level book this is `f* = (q − c)/(1 − c)`.
   - **Fractional Kelly:** `risk.kelly_multiplier` (0.5) × that count, capped at `risk.max_position_pct` (10%) of the bankroll and haircut on thin books. Every share is bought at a level whose own edge clears `risk.min_edge_threshold`.
   - **One execution cost:** the edge, the size and `kelly.conservative_edge` all use the VWAP of the shares sized plus their estimated fee per share. `kelly.limit_price` is the marginal price, i.e. the limit the trade offer uses.
   - **No silent fallback:** if either book is missing, failed or older than `risk.max_book_age_seconds` (30s), no size is given. Gamma-quote figures are shown as informational only.
   - **Warnings:** a Gamma/CLOB gap above `risk.max_quote_gap` (2¢) is warned, and so is a book too thin for the target.
   - **Uncertain estimates:** the multiplier drops to `risk.kelly_multiplier_uncertain` (0.25) when the report has low confidence, evidence grade C/D, possible market-price anchoring, a plausible range wider than `research.max_range_width` or no range at all, or method estimates that disagree or are missing. `kelly.multiplier_reasons` says which.
   - `kelly.conservative_edge` (the edge at the unfavourable end of the range) only raises a warning.
2. **Liquidity** — spread ≤ `risk.max_spread`, 24h volume ≥ `risk.min_volume_24h`.
3. **Correlation** — ≤ `risk.max_per_category` per category; at most one leg per neg-risk event. The category is one of Sports, Crypto, Economy, Finance, Geopolitics, Politics, Tech, Science, Weather, Culture, World, read from Polymarket's tags; with tags of several, the first in this list counts, and with none of them it is `Other`, which has the same limit.
4. **Concentration** — ≤ `risk.max_positions` open positions.
5. **Drawdown** — latest snapshot below `risk.max_drawdown`.
6. **Sanity** — the market is not near-certain (outside `risk.min_market_prob`–`risk.max_market_prob`), and the model's gap to the market is not above `risk.max_edge` (usually a model error, such as a probability for the wrong side).

Independently, at the single order chokepoint (`src/pmbot/trading/orders.py`): the circuit breaker (daily loss / drawdown, buys only, judged on a risk snapshot of the same account — paper or live — taken right before the order; if the live balance cannot be read the BUY is refused), the mandate (`mandate.max_shares_per_order`, `mandate.max_notional_per_order`, `mandate.max_daily_loss`, and `mandate.max_total_exposure` across all open positions and unfilled buy orders — for live, measured on the wallet and the exchange, so positions opened elsewhere count; a live sell may not exceed the wallet's shares less those already offered) apply to **every** order, manual ones included, and the kill switch to every buy. Every buy must also fit in free cash: paper cash, or for live the wallet's USDC less what resting buy orders and unresolved submissions hold. A live buy also needs a clean `pmbot sync` at most `orders.max_sync_age_seconds` old — one that read the exchange without errors and found the ledger and the wallet in agreement on that token; with `orders.auto_sync` (default on) the buy runs that sync itself when needed. An estimate built on evidence grade D is flagged as mostly a prior, and a report that cites market or bookmaker odds (Kalshi, Polymarket, Betfair, sportsbooks, "implied probability" …) is flagged as possibly anchored to the crowd. Both are warnings, not gates; with `--json` they are in `data.warnings` and `data.market_odds_mentions`. A venue name alone (`Polymarket documentation`, `Kalshi's rules`) is not counted: it needs a price cue in the same sentence, and URLs are not scanned.

The adaptive Kelly size is a **hard cap** for AI-originated buys (`analyze`, the agent's `place_order`): `execute_order` re-sizes on fresh books and the current bankroll, re-runs the six checks, requires a still-valid research report and the user's approval, and refuses (never shrinks) a larger order. The cap is per position: shares already held on that side of the market count against it. Manual `buy`/`sell` keep a user-chosen size, bounded by the mandate caps.

**Live orders and crashes.** pmbot signs a live order, stores its exchange id, and only then sends it. If the process dies or the answer is lost, `sync` asks the exchange for exactly that id and books what happened once; the order is never sent again. Right before the send, the exposure cap, the free cash and, for AI orders, the position limits are checked again, counting orders placed since.

A live buy is also refused while Polymarket has the account in closed-only mode, or its location check says trading is blocked or cannot be read. That check sees the address of the machine; whether *you* may trade is yours to know.

<a id="spending-allowance"></a>
**Spending allowance.** An exchange contract can only take pUSD (buys) or outcome tokens (sells) that your wallet allows. pmbot never grants that during an order; you do, once and in a terminal:

```bash
pmbot approve                # the wallet, its balance and the allowances; changes nothing
```

```bash
pmbot approve --amount 200   # up to $200 for each of the three contracts, and selling
```

```bash
pmbot approve --revoke       # take everything away
```

- pmbot trades through three contracts, so together they may take three times the amount. It shows the addresses and that sum, and asks you to type the amount. Each change is a transaction on Polygon.
- Buys use the amount up, so it needs renewing. A new amount replaces the old one, also an unlimited one. Tokens have no amount: a contract may take all of them or none.
- A live buy is refused before it is sent when the allowance is too small, or when the position could not be sold again. If the exchange refuses an order for "balance / allowance", pmbot reads both and says which one is missing.
- To change them, a wallet that is not an EOA needs a [relayer key](#environment-variables) (`POLYMARKET_RELAYER_API_KEY` and its address). `approve` checks that before it asks you, and no other command uses the key. An EOA pays gas in POL instead.
- `approve` never creates a wallet: if the key has none, it says so and stops.
- The typed confirmation stops mistakes. It is no protection against a program with a shell on your machine: keep the private key out of an agent's environment.

**Automatic kill switch.** `sync` turns it on when an order's outcome stays unknown, or the ledger and the wallet disagree on a token, in every sync over 10 minutes, and for what `live.dedicated_wallet` and `live.max_total_loss` describe. It runs before a live buy or by hand: nothing watches the account in between. Only `pmbot resume` turns the switch off, and a problem that is still there turns it on again.

### Known Limitations

- Markets that ask for a crypto price (tag `Crypto Prices`) are left out of `scan` and refused for AI buys, because pmbot does not see that price. So is a market whose tags are missing or cannot be read. Other crypto markets are not affected, and `analyze` still reports on any market. Should Polymarket drop or rename that tag, `Crypto` together with a tag of the price series (`Hit Price`, `Up or Down`, `Multi Strikes`, `Recurring`, `Price Milestone`, `Price Comparison`) still gives such a market away; if all of them changed at once, nothing would.
- Manual `buy`/`sell` do not run the six risk gates (they have no forecast to check). The mandate applies to every order, the kill switch and the circuit breaker to every buy.
- The kill switch refuses buys only: sells and cancels still work, so you can wind down. Buy orders already resting on the exchange can still fill — run `pmbot cancel --all` after `pmbot kill`.
- The kill switch is a file, `~/.polymarket-bot/KILL`, so no settings write can clear it. `kill` writes it first, even when the database cannot be opened, then waits up to 15 s for a BUY that had already passed its check. **Confirmed** means that no BUY commits or is sent after `kill` returns. A live BUY looks at the switch again right before it is sent, so a `kill` while it is being signed stops it. **Not confirmed** means that one BUY may still complete, because it was already leaving; the switch is on either way, and running `kill` again confirms it. `resume` takes the same lock. A file that cannot be read counts as on.
- A BUY checks the switch and the settings on disk once more under a lock (`order.lock`), right before it commits. If a setting that affects trading changed after the order was prepared, the BUY is refused. Sells and cancels never wait for this lock.
- The locks need a POSIX system: Linux, macOS or WSL.
- `config.json` holds every limit, so it fails closed: it is written atomically, and if it cannot be read (or a setting has the wrong type, e.g. `"0.1"` instead of `0.1`, is outside its valid range, e.g. `risk.max_drawdown` 10 instead of 0.1, or contradicts another, e.g. `risk.min_market_prob` above `risk.max_market_prob`) every BUY is refused, the kill switch counts as on, and `pmbot config` / `pmbot mandate` say why. Fix or remove the file to recover (removing it restores the defaults).
- Live positions not opened through pmbot enter the local ledger only when `pmbot sync` imports them; until then the concentration gate and `review` do not see them (the total exposure cap does, from the wallet).
- Live fills that happen after an order is placed (a resting limit order, the rest of a partial fill) are booked when `pmbot sync` runs — by hand, or automatically before a live buy — which also resolves orders whose submission timed out and imports wallet positions opened outside pmbot. Run it before acting on a live `review` suggestion.
- `sync` reports ledger/wallet differences but does not correct them. A token whose difference is not explained by a recent trade (for example shares sold or redeemed outside pmbot) stays a mismatch, and live buys of that token are refused until the ledger and the wallet agree again. Other tokens are not affected.
- The book can move between `analyze` and the order. `execute_order` re-reads the book and the slippage cap bounds the price, but not whether the recommended size is still optimal.
- Paper fills are simulated against the visible book with no queue position, latency or market impact beyond the levels taken, so they are still optimistic. Live orders go to the exchange; their later fills are booked by `sync`.
- With order-book depth, fractional Kelly has no single definition. pmbot uses multiplier × the log-optimal share count, which equals the usual formula on a single-level book.
- The pre-event gate knows an event's start only for sports markets. Elsewhere it relies on the scheduled end, so an event that happens early in an `OPEN_WINDOW` market is not detected.

### Execution Quality

Every order records a **pre-trade estimate** (`orders.pretrade`, schema v5) from the same book its caps were checked on, just before it is submitted:
- the best bid, best ask, mid and touch;
- the bound (the limit, or the touch ± slippage);
- the immediate fill the book allows within the bound (shares, VWAP, levels);
- its estimated fee.

Paper orders fill exactly that walk. A live order records it as an estimate only; what is booked is what the exchange reports.

`pmbot execution` measures each order's fills against that estimate. Every figure is a cost per share, share-weighted, where **+ is worse for pmbot** (paid more on a buy, received less on a sell):

| Metric | Against | Shows |
|---|---|---|
| vs mid | the mid when the order was placed | the full cost of crossing the spread and walking the book |
| vs touch | the best ask (buy) or best bid (sell) | depth beyond the first level, and book movement |
| vs est. | the VWAP the book promised for the immediate fill | how far the real fill strayed from the estimate (≈0 for paper, by construction) |
| vs bound | the limit, or touch ± slippage | room left to the bound (never above 0) |

The report also gives:
- the fill rate (filled ÷ requested shares over filled, cancelled and expired orders);
- the dollar cost against the mid;
- fees.

Paper and live, and each order source (`cli`, `analyze`, `agent`), are reported apart. Some fills are left out of the price metrics:
- Fills booked at the order's limit because `sync` found no trade record have no real price. They are left out of every price metric (but count toward the fill rate), and the report says how many shares that is.
- Orders placed before schema v5 have no estimate. Only `vs bound` and the fill rate apply to them.

**Paper fills checked on a later book.** A paper order takes what the book shows at once; a real one arrives later. So the runtime reads the book again 5 seconds or more after each of its paper fills, and the report shows the share still fillable within the order's bound and the average price difference. It shows how far the book moves, not the effect of pmbot's own order. Nothing else reads it.

**Paper vs live.** For live orders, the same report compares the estimate — what a paper order would have got on that book — with what the order really got:
- **Immediate:** the fills booked within 30 s of the order (the post response and the read-back right after it). They are compared with the estimate on shares (as estimated / less / more), VWAP (the price gap, + = worse) and fee per share.
- **Later:** the shares `sync` booked afterwards, which a paper order (it never rests) would not have had. Their time is when `sync` booked them, an upper bound on when they matched.

Both fees are estimates until the exchange reports actual fees, so the fee gap reflects the role (a maker fill on a taker-only market pays 0) and the prices, not an exchange bill. Some live orders are not compared: those with an unknown outcome (run `pmbot sync`), rejected ones, and those from before the estimate was recorded; the report counts them. No paper trade is ever created for a live order.

These are metrics only: no decision reads them.

### Fees

Every fill stores its fee and where the figure comes from:

| `fee_source` | Meaning |
|---|---|
| `estimated` | Computed from the market's fee schedule (Gamma `fee_schedule`): `shares × rate × (p(1−p))^exponent` per matched level, rounded to 5 decimals, in USDC. Paper fills and live fills booked by `sync`. A maker fill on a `taker_only` market pays 0; elsewhere a maker is charged like a taker (conservative), and rebates are never credited. |
| `actual` | A fee read from the exchange. The SDK gives rates, not the fee charged per trade, so nothing is `actual` yet. |
| `unknown` | The market's fee schedule was not available (and every fill recorded before schema v4). The fee is blank, never counted as 0. |

Realized P&L per trade (`pmbot trades`, the "P&L gross" column) is before fees; the "Fee" column shows each fill's fee (`?` when unknown). The day's realized P&L used by the mandate's daily loss limit is **net of fees** (gross − the fees of the day's fills), and `pmbot mandate` prints today's fees with how many are unknown. `settle` and `calibration` report net P&L and the fees subtracted. Paper cash pays paper fees.

`analyze` and `scan` also show the **edge net of fees**:
- `scan`'s "Net" column (`net_edge` in `--json`) is the edge less the estimated taker fee per share at the market price, on the side the edge points to. A fee larger than the edge leaves 0, never an edge on the other side.
- `analyze` shows the same next to the edge, and under the Kelly size the executable edge of the recommended buy net of the fee of that fill, charged level by level as a paper fill would be (`net_edge` in `--json`: `basis` `sized_fill`, or `best_ask` when nothing is sized). It warns when the gross edge clears `risk.min_edge_threshold` but the net edge does not (no size), and when the market's fee schedule is unknown (`?`: no size, never taken as gross).
- The scan signal, filter and sort, and alerts still use the gross edge (each alert records its net edge and whether it survives fees); `review` judges exits net of the fee, and the forecast and Kelly backtests are gross. Kelly sizing and the AI order checks are net: see below.

#### Net Kelly

`analyze` and every AI-originated buy are sized on the edge **net of the estimated taker fee**, priced at every level of the book, not on the gross edge reduced by a fixed factor. A share bought at ask `p` costs `c(p) = p + rate × (p(1−p))^exponent` and pays $1, so:

- the side is the one with the larger net edge at its best ask, and a level is bought only while `win − c(p)` clears `risk.min_edge_threshold`;
- the log-optimal share count is solved over the net costs; on one level it is `f* = (q − c)/(1 − c)`;
- `kelly.dollars` and the `risk.max_position_pct` cap include the fee; `kelly.executable_edge` is `win − (notional + fee)/shares`, with `kelly.gross_edge`, `kelly.fee` and `kelly.fee_per_share` next to it, and the `DECISION` event records `edge_basis: "net"` and the market's fee schedule.

A market whose fee schedule is unknown gets **no size**: pmbot never falls back to the gross edge. Before an AI buy, `execute_order` also reads the exchange's own fee parameters for the market through the SDK (`/clob-markets/{condition_id}`) and refuses the order when they differ from the Gamma schedule pmbot sized with, or cannot be read. The worst-case price check (the slippage bound) is net of the fee at that price too. The fee formula itself is checked against the SDK's in the test suite. `pmbot fee-check` runs the order-time check over the top markets and reports how many can be sized, how many charge a fee, and which differ, have no schedule on Gamma, or could not be read. Manual `buy`/`sell` and AI sells are unchanged.

### Backtesting

`pmbot backtest` scores pmbot's own records. Four modes:

| Mode | Unit | Answers |
|---|---|---|
| `signals` (default) | the first edge recorded per market in the window | Did the edges `analyze`/`scan` found pay off? |
| `forecast` | each research report (one report = one forecast) | Are pmbot's probabilities any good, and better than the market's? |
| `kelly` | each recorded `analyze` or runtime decision, replayed on its recorded book | Which sizing policy would have grown one bankroll best? |
| `exits` | each position with recorded review observations | Would selling on an exit rule have beaten holding to resolution? |

**Signals** (15-day default lookback):
- Resolved markets are scored against Polymarket resolution (YES = 100%, NO = 0%).
- `--min-edge` filters on |edge| in percentage points (default 0.5pp); `--min-price`/`--max-price` keep tradeable prices only (default 5–95¢).
- Brier scores for model and market, skill score, hit rate with a Wilson 95% CI.
- **Flat-bet P&L** buys one share per resolved signal at the price seen then. Open signals marked to today's price are shown on their own line as an estimate; they are never added to realized P&L.
- Edge rows recorded at or after a market's recorded close are left out.

**Forecast** (180-day default lookback) — what each metric means:
- **Brier score:** mean squared error of the YES probability; 0 is perfect, 0.25 is a coin flip.
- **Log loss:** punishes confident misses much harder than Brier. Probabilities are clipped to [1e-6, 1 − 1e-6] inside the metric only.
- **Skill:** `1 − Brier(model) / Brier(market)` on the same forecasts. The market baseline is the price read right after the research finished, since the model could read news up to then; reports from before 0.11.2 have only the price from before it. The report says how many of each it scored. Forecasts without one are counted and left out of this comparison.
- **Cohorts:** `first` and `latest` take one forecast per market (so a market researched ten times does not count ten times); `all` takes every distinct report. The 95% intervals come from a bootstrap with a fixed seed that draws whole **events**, because two markets of one event resolve together. Below 30 events no interval is shown.
- **Calibration:** forecasts bucketed by probability, with unique-market counts, observed YES rate, absolute error and a Wilson interval. Buckets under 10 forecasts are marked `low n`.
- **Breakdowns:** by category, evidence grade, research confidence, provider, model and horizon (time to scheduled end).
- **Research mode:** only reports of the active `research.mode` are scored; reports of the other mode in the window are counted in a warning, never pooled. (Forecast memory, `pmbot memory`, pools both: the researcher's prompt is the same in both modes.)
- **Ranges:** aggregate only. Forecasts are grouped by range width, and the observed YES rate is compared with the average range. This is a diagnostic, not a coverage rate, because the range is not a calibrated interval.
- **Not scored:** forecasts made after the market closed, after the event started (or with a result pending), or after the scheduled end, since the research may have seen the result. Each is counted. The gate now refuses such research up front; this catches reports made before it existed.
- **Timing breakdown:** `PRE_EVENT`, `OPEN_WINDOW` and `TIMING_UNKNOWN` forecasts are reported apart, and `unrecorded` marks reports made before timing was recorded.

```bash
pmbot backtest                              # signals, 15-day lookback
pmbot backtest --days 30 --min-edge 10      # signals with a 10pp threshold
pmbot backtest --category Crypto            # filter by category
pmbot backtest --export results.csv         # per-market detail
pmbot backtest --mode forecast              # forecasts, 180-day lookback
pmbot backtest --mode forecast --json       # the full evaluation as JSON
pmbot backtest --mode forecast --export forecasts.csv   # one row per forecast
pmbot backtest --mode kelly                 # sizing policies, 180-day lookback
pmbot backtest --mode kelly --export bets.csv           # one row per bet and policy
pmbot backtest --mode exits                 # exit rules, 180-day lookback
pmbot backtest --mode exits --export exits.csv          # one row per position and rule
```

Example `--mode forecast` output (**synthetic data**, only to show the layout):

```text
Forecast evaluation — 180-day lookback (each research report is one forecast)
  Forecasts      56 over 49 market(s) · 48 scored · 7 unresolved
  Not scored     0 made after the close · 1 made after the scheduled end
  ⚠ Skill vs the market is not distinguishable from zero (95% CI -6% to +30%): no evidence yet that the model beats the market.
  ⚠ Calibration buckets with fewer than 10 forecasts are noise.

Scores (lower Brier / log loss is better; skill > 0 beats the market)
┌────────┬────┬──────┬───────┬─────────────┬──────────┬────────┬───────────┬───────┬────────────┬────────┐
│ Cohort │  n │ Mkts │ Brier │     95% CI* │ Log loss │ Paired │ Brier mkt │ Skill │    95% CI* │ LL mkt │
├────────┼────┼──────┼───────┼─────────────┼──────────┼────────┼───────────┼───────┼────────────┼────────┤
│ first  │ 42 │   42 │ 0.150 │ 0.108–0.197 │    0.463 │     42 │     0.176 │ 14.9% │ -0.06–0.30 │  0.534 │
│ latest │ 42 │   42 │ 0.150 │ 0.108–0.197 │    0.463 │     42 │     0.176 │ 14.9% │ -0.06–0.30 │  0.534 │
│ all    │ 48 │   42 │ 0.147 │ 0.103–0.194 │    0.453 │     48 │     0.177 │ 16.7% │ -0.08–0.35 │  0.536 │
└────────┴────┴──────┴───────┴─────────────┴──────────┴────────┴───────────┴───────┴────────────┴────────┘
  …calibration table, breakdowns and range diagnostics follow
```

**Kelly backtest.** `--mode kelly` asks a different question: given the forecasts pmbot made, which sizing policy grows a bankroll best?

- **Replay:** recorded `analyze` and runtime decisions and verified resolutions, in time order. Each policy gets its own `paper.bankroll` and sizes on the cash it has at that moment, on the asks recorded with the decision, under the max position and minimum edge then in force. One position per market and policy, held to resolution.
- **Policies:**
  - `pmbot`: the recorded multiplier (half, or quarter when uncertain), with the per-order caps and minimum size recorded with the decision;
  - `full`, `half`, `quarter`: fixed multipliers;
  - `range-low`: the recorded multiplier, at the unfavourable end of the probability range;
  - `flat-2%`: a non-Kelly baseline, 2% of the starting bankroll per bet.
- **Replayed decisions:** made before the event and before the close, with point-in-time data. Their liquidity and sanity gates passed, evidence was not grade D, and the snapshot holds asks. Everything else is counted by reason.
- **Reported per policy:** bets, resolved and won, staked, P&L, ROI, final equity (open positions at cost), ln(growth) and max drawdown.
- **Fees:** sized and booked net of the fee schedule recorded with the decision. Decisions from before 0.11.3 have none: they are replayed gross and counted in a warning.
- **By source:** a second table splits the decisions into `analyze` and `runtime`.
- **Not modelled:** the mandate's loss and exposure limits, the circuit breaker, exits, other takers, and depth past `history.book_levels`. Bets that used every recorded level while the live book had more are flagged.
- **Sample size:** with fewer than 30 resolved bets per policy it says the differences are noise. Expect weeks of `analyze` and `settle` before it means anything.

**Exit backtest.** `--mode exits` replays the observations `review --record` and `review --shadow --record` kept while each position was open, and compares exit rules with holding to resolution.

- **Unit:** one position, from one source: `shadow`, `paper` or `live`. Sources are reported apart and never pooled, since one market can appear in several. Read `shadow` first: paper results also measure which signals someone chose to buy.
- **Rules:**
  - `hold`: hold to resolution;
  - `pmbot`: sell at the first `EXIT` review recorded;
  - `pmbot+reassess`: sell at the first `EXIT` or `REASSESS`;
  - `edge<0`, `edge<-5pp`: sell once the hold edge falls below the threshold;
  - `range-low<0`: sell once the hold edge is negative at the unfavourable end of the range.
- **A sale:** at the first observation that triggers the rule, sell the liquidatable shares at the recorded bid VWAP net of the taker fee and hold the rest to resolution. Observations without a hold edge (no or stale report, no bids) do not trigger the edge rules.
- **Left out:** observations made after the close, or with data after the observation time; positions whose market has not resolved.
- **Reported per source and rule:** exits taken, P&L, ROI, the difference from holding with a 95% bootstrap interval over positions, and how many positions the rule helped or hurt.
- **Fees:** reviews recorded before 0.11.2 have no net price; they are replayed gross and counted in a warning. A review whose fee was unknown never sells.
- **Not modelled:** the 2¢ slippage cap of the suggested `sell` (the recorded VWAP walks every visible bid), and the time between reviews: an exit comes as late as the review interval. The replay follows the position as first observed, not later manual trades.
- **Sample size:** it warns below 30 resolved positions per source. It needs `review --shadow --record` on a schedule (see the cron example under Historical Data) and `settle` runs.

**Forecast skill is not trading performance.** The forecast mode ignores spreads, fees, sizing, fills and exits. A good score does not prove the strategy makes money, and small samples prove nothing either way. Keep three P&L figures apart:
- **realized:** settled or sold, in the ledger;
- **unrealized (mark-to-market):** open positions at today's price;
- **estimated liquidation (`review`):** what the bids would pay now, before and after the taker fee, with no fill guaranteed.

Realized P&L in the ledger is net of fees where it says so (see [Fees](#fees)).

### Forecast Memory

`pmbot memory` recalls pmbot's own resolved research forecasts, **strictly as of a point in time**: which kinds of markets the model gets wrong, and in which direction.

- **Two timestamps.** A past forecast counts only if it was **made** before the as-of time **and** pmbot had **observed its outcome** (`settle`) by then. A market that closed earlier but was settled later is not known yet. Nothing after the as-of time is used, not even counted, so `--as-of` replays what pmbot could have known on a past date.
- **Which forecasts:** valid ones only (made before the close and the event start), and the last one per market, so a market researched many times does not dominate.
- **Reported:** Brier score, the market's Brier on the same forecasts (the price read right after each report) and the skill against it, the **bias** (mean forecast − outcome: positive means too high on YES), the same bias weighted by recency (half-life 90 days), and the most recent examples. Below 30 forecasts the figures are flagged as anecdotes.
- With a market argument, the market's category is used and the market itself is left out.
- **Read-only.** The memory changes no research prompt, Kelly size or gate. Feeding it into research would change forecasts and is a separate decision (see `docs/roadmap/v0.8-forecast-memory.md`).

### Historical Data

Order books cannot be reconstructed afterwards, so pmbot records point-in-time data as it runs (`history.enabled`, on by default):

| Event (`audit_log` type) | Written when | Holds |
|---|---|---|
| `RESEARCH` | a new research report is made (never for a cache hit) | report id, probability, range, method estimates, confidence, grade, category, horizon, market price read before the run, normalization notes, prompt/schema hashes, how much of the search results was cut for stating a price, and the market's own text as the model was given it (`market_text`: question, criteria, dates) |
| `DECISION` | `analyze` (CLI or agent), and each entry the runtime sized to the end | the report used, Gamma quote, snapshot id, edge, the Kelly chain (raw fraction, multiplier and reasons, haircut, shares, bankroll), gate rejections, settings, versions |
| `SCAN_SIGNAL` | a `scan` candidate passes the edge filter | report, edge, Gamma quote (no extra API calls) |
| `RESOLUTION` | `settle` sees a verified outcome (exchange status `resolved`/`settled`), once per market, positions or not | outcome (`YES`, `NO` or `SPLIT`) and what a YES share paid, actual close time, when pmbot saw it |
| `FILL_CHECK` | after each paper fill of the runtime, at least 5 seconds later; read by `execution` | the same book again: how many of the filled shares could still be had within the order's bound, at what average price, best bid and ask, or why it could not be read |
| `SHADOW_OPEN` | an `analyze` decision passes the gates with a CLOB size (one open per market) | the hypothetical position: side, shares, entry VWAP, cost, the decision and report it came from, sizing policy |
| `ARB_SCAN` | each `arb-scan` (also every scan of `--interval`); read by `arb-report` | the structurally verified events checked, with each basket's touch edges, size, cost, profit and fee source; the count of unverified events |
| `REVIEW_OBSERVATION` | `review --record` (`mode` paper, live or shadow) | per position: report, probability and range for the side held, hold edge, action, liquidatable shares, slippage assumption, data warnings |

- **Order books:** `analyze` fetches the YES and NO books **before** deciding and writes the top `history.book_levels` (5) levels per side to `snapshots/YYYY-MM-DD.jsonl`; `review --record` writes the book it used. Sizing prices on these same books. With `history.book_levels 0` they are still fetched for sizing, and only the snapshot file is skipped.
- **Time stamps:** every event carries `decision_at` and `data_at` (newest local fetch it used) and `pit_ok = data_at ≤ decision_at`. The exchange's own book time is kept separately (`exchange_ts`), since it can run ahead of the local clock.
- **Evidence:** each report keeps the sources its searches returned or it cited (address, title, date, up to 2,000 characters of text, content hash) in `research_evidence`, the model's raw answer, and the model that answered.
- **Outside text:** market titles and descriptions, search results and tool results go into prompts inside labelled `<untrusted_data>` blocks, with the rule that nothing in them is an instruction. This lowers the risk of a hidden instruction in a web page; it does not remove it. The risk rules in Python do not depend on it.
- **Storage:** nothing is written outside `PM_BOT_HOME` and no credential is recorded. Files are never deleted automatically: each day is one file, so archive or delete old days by hand. Recording failures show as warnings and never stop a command.

Shadow review, by hand or on a schedule (pmbot has no scheduler of its own):

```bash
pmbot review --paper --record
# crontab -e — every 30 minutes, paper account
*/30 * * * * cd /path/to/repo && .venv/bin/pmbot review --paper --record --json >> ~/.polymarket-bot/review-cron.log 2>&1
```

Each run records one observation per position, linked to the previous one; `unchanged_since_prev` marks a repeat where nothing moved. These observations, together with the `RESOLUTION` events, are the inputs a later exit-policy backtest needs (exit on signal vs. hold to resolution).

**Shadow portfolio.** `review --paper --record` only sees positions someone chose to paper-buy, so an exit study built on it measures that choice as much as the exit rule. With `shadow.enabled` (on by default), every `analyze` decision that passes the risk gates with a CLOB size, from the CLI or the agent, also opens a **hypothetical** position.

- **Size and entry:** the decision's own recommendation, at the bankroll that decision used, entered at the recommended VWAP.
- **One per market:** later passing decisions are not added while one is open.
- **Grade D:** evidence grade D opens none, the same rule the trade offer follows.
- **No orders:** nothing is placed, and the ledger is untouched.

`pmbot review --shadow` reviews the open ones with the usual rules, but suggests no sells. It also prints a summary: open positions and their cost, and for markets `settle` has seen resolve, the hold-to-resolution P&L (gross of fees).

```bash
# crontab -e — every 30 minutes, shadow portfolio
*/30 * * * * cd /path/to/repo && .venv/bin/pmbot review --shadow --record --json >> ~/.polymarket-bot/shadow-cron.log 2>&1
```

Shadow positions still cover only markets someone analyzed. Their sizes follow the bankroll each decision saw (paper or live), not a separate virtual bankroll; simulating one bankroll across concurrent positions is the later portfolio-simulation step.

### Paper Mode

A live market BUY (no limit) spends what the requested shares cost on the order book just read, up to the bound, rounded up to the cent; it never sends shares × bound, which a better-priced book would turn into more shares than were sized. If the book improves before the match and more shares fill, they are booked as the exchange reports them and logged as `ORDER_OVERFILL`. A sell of tokens the ledger has no cost basis for (bought outside pmbot) is booked, but its P&L is unknown: it is logged as `BASIS_UNKNOWN`, and `pmbot mandate` shows how many such shares were sold today (they are not in today's realized P&L).

Paper is the default: orders go to the local paper ledger unless you pass `--live` or set `PM_BOT_LIVE=true` (and `PM_BOT_PAPER=true` forces paper even then). Paper orders walk the live order book up to their bound (the limit, or the touch ± `--slippage`), so a large order pays the VWAP over the levels it takes. Whatever the book cannot fill within the bound is not filled: the order reports `partial` and the ledger records only the shares filled. A limit that does not cross stays `unfilled` (paper has no resting orders). `analyze`, `review` and paper fills share one book walk, so a recommendation executed at once on the same book fills at the VWAP it showed. Paper assumes pmbot is the only taker and the book does not move, so its fills are still optimistic. Settlement, calibration and backtests score paper positions the same way as live ones. Without a usable private key (unset, placeholder or malformed) paper sizes against a hypothetical `paper.bankroll`; an explicit `--live` is refused.

## Paper runtime

`pmbot run --paper` collects data on a schedule, so the forecast evaluation and the research-mode A/B fill up without anyone running commands by hand. One cycle, in order:

0. **Reconcile**: finalises paper orders an older version left in `submitting` (from their fills, never re-booked) and checks the ledger for anomalies. An anomaly is audited, shown in red by `run --status`, and blocks entries until it is resolved. If reconcile fails, exits and entries are skipped.
1. Records resolved outcomes (`settle`).
2. **Held refresh** (autonomy only): researches markets the runtime holds before judging them. First those with no report or a price move above `research.max_price_move`, then those whose report expired and is over 24 h old; largest move first. Each is one normal research run, without an A/B shadow, inside the LLM-call and web-search caps and at most `autonomy.max_held_refreshes_per_day`. It does not count towards `research.daily_limit`, which the scan could otherwise use up first; so a day can hold that many runs more. With `research.daily_limit` at 0 there is no research at all.
3. Records review observations of paper and shadow positions (`review --record`, cache only).
4. **Exits** (autonomy only): an `EXIT` verdict on a position the runtime opened becomes a paper sell of its current ledger shares. Manual positions are never touched.
5. Runs the edge scan (`runtime.scan_limit` markets closing within `runtime.closing_within_days`) within `research.daily_limit` and the LLM-call and web-search caps. `research.ab_fraction` samples A/B pairs as in `scan`.
6. **Entries** (autonomy only): opens paper positions from this cycle's candidates, ranked by net edge, sized by the same net Kelly as `analyze`, within the quotas below.

With `autonomy.paper` off (the default) it places **no order** of any kind and needs no wallet key. With it on, every order is a paper order with source `runtime`, built by `prepare_order` and booked by `commit_prepared` in one transaction with its decision row; a live order is refused before any network call.

### Unattended operation

For a machine that runs the paper runtime day and night ([design](docs/roadmap/v0.12-24-7-operation.md)). **It needs no wallet key: put none on it.**

**1. Schedule.** `deploy/` holds a systemd service and timer: one cycle an hour, stopped if it takes longer than 50 minutes. Set the path to `pmbot` in `ExecStart` if yours differs, then:

```bash
mkdir -p ~/.config/systemd/user
cp deploy/pmbot-run.service deploy/pmbot-run.timer ~/.config/systemd/user/
systemctl --user daemon-reload
systemctl --user enable --now pmbot-run.timer
sudo loginctl enable-linger "$USER"   # keep it running while you are logged out
```

Remove the cron entry first: the lock keeps two cycles from running at once, but both would be scheduled. Empty `runtime.active_hours`. Logs: `journalctl --user -u pmbot-run`.

**2. Alerts.** Two channels, both optional, set in `~/.polymarket-bot/.env`. Use both: a dead machine cannot send a message.

| Channel | Set | What it does |
|---|---|---|
| Heartbeat | `PM_BOT_HEARTBEAT_URL` | Called (GET, no data) after every cycle that ran. A dead-man service of your choice alerts you when the calls stop. Set it to one hour, with one hour of grace |
| Telegram | `PM_BOT_TELEGRAM_TOKEN`, `PM_BOT_TELEGRAM_CHAT` | One message when a problem starts, one when it is over, and a daily summary |

Problems: a failed, blocked or crashed cycle, degraded mode, an anomaly, the circuit breaker, the kill switch, a failed backup, blocked research, and a held position without a usable review for 6 hours. Two faults that often pass by themselves are told only at the third cycle in a row: research runs that fail or do not start because the provider is busy (a cycle that had nothing to research is passed over), and an exchange clock that cannot be read. The daily summary counts cycles, orders, research runs, LLM calls, searches and tokens. Messages hold no key, address, amount or P&L. A message that could not be delivered is sent again at the next cycle. An alert that fails never changes a cycle or its exit code. pmbot takes no command over Telegram. Check with `pmbot notify --test`; mute Telegram with `pmbot config runtime.alerts false`.

**3. Clock.** With autonomy on, each cycle compares the machine's clock with the exchange's. More than 30 seconds apart, no position is opened until it is right again; exits still run. Turn on time synchronisation (`timedatectl set-ntp true`).

The first two reads of a cycle, this clock and the outcomes of closed markets, wait out a short network failure: up to two more tries, 5 and then 15 seconds later. `run --status` shows `network_retries` on the step when that happened. Without an answer after the third try nothing changes from before: an unread clock is a warning, and unread outcomes make the cycle partial, so no position is opened in it or in the next one. Orders are never sent again.

**4. Backups.** Once a day (UTC) the database is copied to `~/.polymarket-bot/backups/`, checked, and the last `runtime.backup_keep` (14) are kept. They are on the same disk, and hold neither `.env`, `config.json` nor the order-book snapshots: copy the folder elsewhere if you need to survive a lost disk.

**5. Moving or updating.** Stop the timer first (`systemctl --user stop pmbot-run.timer`) and wait until `pmbot run --status` says idle. To move, copy `~/.polymarket-bot` to the new machine and **never start the old one again**: the lock works on one machine only, and two copies of one account drift apart. To go back after an update, check out the earlier version; a database that was migrated needs its backup too.

### Autonomous paper trading (`autonomy.paper`)

```bash
pmbot config autonomy.paper true     # starts epoch 1 at the next cycle
pmbot run --status                   # autonomy, runtime P&L by epoch, last decisions
pmbot config autonomy.paper false    # ends the epoch; open positions stay (sell them by hand or let them resolve)
```

- **Quotas** (`autonomy.max_entries_per_cycle`, `max_entries_per_day`, `max_open_positions`) count decisions that are filled, partial or pending; skipped, rejected and unfilled ones never use quota. They are counted again inside the commit transaction.
- **Idempotency:** one entry decision per research report (a re-run of the cycle writes nothing new); one exit decision per position per review.
- **Final or tried again:** a refusal by policy (evidence, roles, fee schedule, Kelly size 0, thin edge, stale report) and any fill result are final for that report. A failed read, a book that ran away or went old, a settings change, `kill` or a busy lock is not: the report is decided again next cycle. Refusals of the order itself get 3 tries in all. Neither kind uses quota.
- **Entry price:** a BUY carries the last price Kelly sized as its limit and never fills above it. When the book moves first, it is sized once more, at most `autonomy.max_entry_slippage` above the first limit.
- **No usable report on a held position:** once its result may be public (in play, past the end, result proposed) it is held to resolution. Otherwise (budget spent, account error, provider down) it is **unreviewed**: `run --status` shows it with its age, it is retried every cycle, and after 24 h it stops entries. It is never sold for that. A report past its TTL but under 24 h old, without a large move, still judges an exit, never a BUY.
- **No price stop:** a falling price forces new research; it never sells by itself.
- **Degraded mode** (reduce-only for one cycle: exits run, entries are skipped and say why): the previous or the current cycle was partial or blocked, research failed for more than half the markets tried, more than half the candidates' books failed to fetch, a position was unreviewed for over 24 h, or reconcile found an anomaly. A kill switch, degraded mode or a tripped breaker never blocks an exit.
- **Sells** need held shares read from the ledger (a database error refuses the sell), a bid book that is not empty or crossed, and a walked VWAP no more than `autonomy.max_exit_slippage` below the review's.
- **Account value:** equity is cash plus what the bids would pay for every open position now, net of the taker fee; the drawdown and the breaker's daily loss use it. A position whose book cannot be read makes the value unknown: no snapshot is written and entries wait, exits still run. A new position therefore starts with a small loss, the spread and the exit fee.
- **Epochs:** an epoch starts when autonomy is turned on, and again whenever `paper.bankroll`, `autonomy.evidence_plan`, a `risk.*`, `mandate.*`, `autonomy.*`, `orders.*` or `review.*` setting, a `research.*` setting other than the budgets and A/B sampling, the model, the prompts or the strategy version changes. The kill switch does not start one. A position's P&L belongs to the epoch that opened it, wherever it closes. Positions with an unknown fee or an anomaly are counted and left out of the P&L.
- **Rehearsal or evidence:** an epoch is a **rehearsal** until `autonomy.evidence_plan` holds the SHA-256 of the [approved plan](docs/roadmap/p3-evidence-plan.md); no result from a rehearsal counts, and neither does an epoch from before strategy v4.0. Setting or changing the hash starts a new epoch. A research budget changed while an epoch runs is recorded and shown with it. The P&L in `run --status` is "monitoring, not a read".
- **Start of an evidence epoch:** it waits until no paper position is open, and buys nothing until then; `run --status` says what it waits for. It does not start with a plan this pmbot does not know, or one approved for another strategy version. In one transaction it records the epoch, the account's equity, cash and open positions, and starts the high-water mark and the day's loss again at that equity. `run --status` and `pmbot evidence` show them, with the largest order as a share of the equity. A rehearsal epoch resets nothing.
- **Frozen strategy:** `tests/test_replay.py` compares the decisions made from fixed inputs, the prompt hashes and the default settings with a stored file, so a change to any of them is noticed.
- **Manual paper BUYs are refused** while autonomy is on; manual sells still work. **During an evidence epoch manual paper sells are refused too**, also after `autonomy.paper` was turned off, until the next cycle has ended the epoch: they would change the account it measures.

Check the ledger at any time (invariant 10, no rows = consistent):

```sql
SELECT o.id, o.filled_shares, COALESCE(SUM(f.shares), 0) AS fills
FROM orders o LEFT JOIN fills f ON f.order_ref = o.id
WHERE o.mode = 'paper' GROUP BY o.id HAVING ABS(o.filled_shares - fills) > 1e-6;
```

A failed step is recorded and the next one still runs; the next cycle retries it. A config problem blocks the cycle. Only one runtime runs at a time: an OS lock (`run.lock` in the app home) is released by the OS if the process dies. Every cycle writes a heartbeat row.

```bash
# cron: every hour, at minute 7
7 * * * * pmbot run --paper >> ~/.polymarket-bot/run.log 2>&1

# or only during working hours (08:07 to 17:07, cron's local time), and tell
# the status about it so the night is not reported as missed:
#   pmbot config runtime.active_hours 8-17
7 8-17 * * * pmbot run --paper >> ~/.polymarket-bot/run.log 2>&1
```

```ini
# ~/.config/systemd/user/pmbot-run.service
[Service]
Type=oneshot
ExecStart=%h/.local/bin/pmbot run --paper

# ~/.config/systemd/user/pmbot-run.timer  (systemctl --user enable --now pmbot-run.timer)
[Timer]
OnCalendar=hourly
Persistent=true
[Install]
WantedBy=timers.target
```

Without a scheduler, `pmbot run --paper --interval 60` loops in the process and holds the lock throughout. The first Ctrl+C or SIGTERM stops after the step in progress.

Exit codes:

| Code | Meaning |
|---|---|
| 0 | ok |
| 1 | a step failed, or a usage error |
| 2 | blocked by a config problem |
| 3 | another run holds the lock |
| 4 | database error |
| 130 / 143 | interrupted (SIGINT / SIGTERM) |

`pmbot run --status` (and one line in `pmbot status`) shows:
- the last runs;
- a **missed** run: no ok run within 2 × `runtime.expected_interval_min`. With `runtime.active_hours` (for example `8-17`, local time, both hours included, may wrap midnight) only time inside those hours counts, so a machine that runs 8 to 10 hours a day is not flagged every morning;
- a **crashed** one: a cycle whose process died;
- research used today against the caps, and how today's runs ended: reports, failed, ended by a busy provider, not started. It warns when a busy provider ended more than 10% of the runs of the last 7 days: such a model is not fit for an evidence epoch;
- data progress, as counts only (no score, so looking does not count as a read): resolved markets in the active research mode against the minimum sample (30), how many await resolution, A/B pairs sampled and scored, and when the next recorded read (`backtest --mode ab --record`) is due.

Set `research.daily_limit`, `research.max_llm_calls_per_day` and `research.max_web_searches_per_day` explicitly before a long run: they are the runtime's only spend. A research run that fails is charged its worst case. An account error (no credentials, a rejected key, no credit) stops research for the scan instead and is charged nothing. A string of failures can therefore use up the day's caps without much real spend. The cycle's scan step reports `research_failed` with the first reason, and `run --status` lists today's failures with their reasons.

`run --status` also shows the tokens used today, what a fully counted research run used on average over 7 days (multiply by your model's price for its cost), and where the markets of the last 7 days' scans went: how many were fetched, left out and why, and eligible, and their categories. The counts of each cycle are kept in the database (`runs.steps_json`, `detail`).

## Scripting & Parallel Use

Install once and call the `pmbot` binary directly — every invocation is a separate process with its own SQLite connection (WAL mode, busy timeout), so fanning out is safe:

```bash
# Install once globally
pipx install .

# Then fan out as much as you want
parallel -j 8 'pmbot market {} --json > {}.json' ::: slug-a slug-b slug-c
```

Warnings (for example an invalid `POLYMARKET_PRIVATE_KEY`) go to stderr, so `--json` stdout stays clean. `analyze` runs in parallel each spend a research run against `research.daily_limit`.

## Agent Usage

Every command supports `--json` for structured output, making the bot easy to orchestrate from scripts or AI agents.

```bash
pmbot search crypto --json
pmbot events bitcoin-above-on-december-18-2026 --json
pmbot market <slug> --json
pmbot analyze <slug> --json
pmbot buy <slug> 10 42 yes --paper --yes --json
pmbot portfolio --paper --json
```

Halting live trading: `kill` refuses new buys at once; buy orders already resting on the exchange can still fill, so cancel them too. It prints how many the ledger has, and how many have an unknown outcome (`pmbot sync`). Sells still work.

```bash
pmbot kill "news pending"
pmbot cancel --all --live
pmbot resume
```

### Settlement

`settle` (and each `run` cycle) books money only on a result the exchange has verified, at what it pays:

| Closed and verified, prices at | What happens |
|---|---|
| 1 / 0 | settled at once |
| 0.5 / 0.5 (a split, often a cancelled match) | settled at $0.50 a share once a second reading, at least 24 h after the first, agrees |
| anything else, or a price is missing | waits; after 72 h a `SETTLEMENT_UNCLEAR` audit entry is written |

A market that is closed but not verified, or is disputed, waits too. A split counts in P&L, cash and the daily loss, and in no forecast score. Each position is settled once, in one transaction. If a settled market later shows another payout, nothing is changed: `run --status` shows it and runtime entries stop. pmbot sees that only while it still fetches the market, for an open position or an unscored forecast.

### Reading the evidence

`pmbot evidence` answers the question of the [approved plan](docs/roadmap/p3-evidence-plan.md) once, by the rules written before any evidence existed ([details](docs/roadmap/v0.11.7-rate-limits-and-evidence-read.md)).

- **Before the date** it shows the events entered of 600, how many are still open, the days so far, and the earliest and latest possible read date. It shows no return, P&L or win rate. The date is the end of the first UTC day on which 90 days are over and no event of the sample is open, at the latest 45 days after the 600th event.
- **`pmbot evidence --read`** is refused until then. It needs the runtime to be idle, makes a snapshot of the database in `~/.polymarket-bot/evidence/epoch-<N>.db`, takes everything from that, and writes the result to `epoch-<N>.json` and the audit log. A second `--read` shows the stored result; after a crash at any step it goes on with the same snapshot.
- **Counted at the cut-off,** from fills and settlements, whenever the command is run. An event still open is a loss of what was not sold. A position with an unknown fee or an open anomaly loses its whole cost.
- **Refused, without using up the read,** when a position's P&L differs from its fills, or an anomaly belongs to no position. The message names it. The refusal is recorded and its snapshot kept; after a repair, `--read` makes a new one with the same cut-off, and the result names the refusal.
- **The result** is `passed`, `not passed` or `not enough data`, with the four conditions. The holdout is opened only when the first three hold. An epoch that a changed setting ended early is `void` and is never read; one that reached the drawdown limit is `not passed`.
- A pass turns nothing on. A fail means "not shown", not "no edge".

Each plan is known by its SHA-256. A plan that is approved again needs a pmbot release that holds its hash.

### Upgrading to 0.11.1

The first command after the upgrade migrates the database. It first writes a checked copy to `~/.polymarket-bot/backups/`; if the copy fails its checks, the database is left as it was. Stop cron while you upgrade.

To go back: stop pmbot, put the backup in place of the database (and delete the `-wal` and `-shm` files next to it), then install 0.11.0. Whatever was recorded after the upgrade is lost. 0.11.0 does not know the `KILL` file, so run its own `kill` again if the switch must stay on.

### JSON Response Format

All responses follow the same envelope (keys inside `data` are snake_case):

```json
{
  "ok": true,
  "command": "analyze",
  "data": {
    "market": { "slug": "...", "question": "...", "best_bid": 0.19, "best_ask": 0.2 },
    "report": { "probability_yes": 0.16, "confidence": "moderate", "evidence_grade": "B", "drivers": [] },
    "edge": { "model_prob": 0.16, "market_prob": 0.195, "edge": -0.035, "confidence": "moderate", "signal": "overpriced" },
    "kelly": { "side": "no", "shares": 0 },
    "risk_gate": { "passed": false, "checks": [] }
  },
  "timestamp": "2026-12-18T10:00:00.000Z"
}
```

Errors return `"ok": false` with an `error` object containing `code` (`INVALID_ARGS`, `NOT_FOUND`, `UPSTREAM_UNAVAILABLE`, `ORDER_REJECTED`, `NOT_CONFIGURED`, `BUDGET_EXCEEDED`, `RESEARCH_BLOCKED`, `ERROR`) and `message`. Exit code is 0 for success, 1 for failure.

### Example Orchestration Flow

```bash
# 1. Find an event, then its markets
EVENT=$(pmbot search crypto --json | jq -r '.data[0].slug')
MARKET=$(pmbot search "$EVENT" --json | jq -r '.data.markets[0].slug')

# 2. Analyze the top pick
ANALYSIS=$(pmbot analyze "$MARKET" --paper --json)
EDGE=$(echo "$ANALYSIS" | jq '.data.edge.edge')
PASSED=$(echo "$ANALYSIS" | jq '.data.risk_gate.passed')

# 3. Trade only if every gate passed and the edge is large enough
if [ "$PASSED" = "true" ] && (( $(echo "${EDGE#-} > 0.05" | bc -l) )); then
  SIDE=$(echo "$ANALYSIS" | jq -r '.data.kelly.side')
  SHARES=$(echo "$ANALYSIS" | jq '.data.kelly.shares')
  pmbot buy "$MARKET" "$SHARES" "$SIDE" --paper --yes --json
fi

# 4. Check portfolio
pmbot portfolio --paper --json
```

The `watch --json` and `watch --scan --json` commands output NDJSON (one JSON object per tick or scan cycle), suitable for streaming pipelines.

## Configuration

### Environment Variables

The setup wizard (run automatically on first launch, or invoke with `pmbot init`) handles this interactively. To edit by hand:

```bash
cp env.example ~/.polymarket-bot/.env
chmod 600 ~/.polymarket-bot/.env
```

**Required (one LLM provider):**

| Variable | Description |
|----------|-------------|
| `ANTHROPIC_API_KEY` | Anthropic (Claude), the default provider. Or sign in with `ant auth login` instead of a key |
| `DEFAULT_MODEL` | Model id; the prefix selects the provider (default `claude-sonnet-5-6`) |

**Optional:**

| Variable | Description |
|----------|-------------|
| `POLYMARKET_PRIVATE_KEY` | Signer private key (0x + 64 hex) — only for live trading. A placeholder or malformed key disables live trading |
| `POLYMARKET_WALLET` | Funder address (Poly Proxy / Safe from polymarket.com/settings); empty = the signer's Deposit Wallet |
| `POLYMARKET_API_KEY` / `POLYMARKET_API_SECRET` / `POLYMARKET_API_PASSPHRASE` | Reuse existing CLOB API credentials instead of deriving them |
| `POLYMARKET_RELAYER_API_KEY` / `POLYMARKET_RELAYER_API_KEY_ADDRESS` | Only for `pmbot approve --amount` / `--revoke`, unless the wallet is an EOA: Polymarket's relayer sends those transactions. Create the key at polymarket.com → Settings → API Keys → Relayer API Keys; the address is the one that owns it |
| `PM_BOT_LIVE` | `true` makes live trading the default (needs a usable private key); otherwise live needs `--live` on each command |
| `PM_BOT_PAPER` | `true` forces the paper ledger, even with `PM_BOT_LIVE=true` |
| `PM_BOT_HOME` | Data directory (default `~/.polymarket-bot`) |
| `OPENAI_API_KEY` | OpenAI |
| `GOOGLE_API_KEY` | Google (Gemini) |
| `XAI_API_KEY` | xAI (Grok) |
| `OLLAMA_BASE_URL` | Local Ollama (default `http://127.0.0.1:11434`) |
| `PM_BOT_HEARTBEAT_URL` | Called after every runtime cycle, for a dead-man service |
| `PM_BOT_TELEGRAM_TOKEN` / `PM_BOT_TELEGRAM_CHAT` | Bot token and chat id for the runtime's alerts |
| `TAVILY_API_KEY` | Tavily web search for non-Claude research, for Claude with `research.search tavily`, and for the agent |

> **Note:** Live trading is opt-in. A private key alone does not make orders live: pass `--live`, or set `PM_BOT_LIVE=true`. Every order still asks for confirmation unless `--yes`.
>
> **Upgrading:** earlier versions traded live whenever a valid key was set and `PM_BOT_PAPER` was not `true` (`pmbot init` wrote `PM_BOT_PAPER=false` for live). That no longer opts in: commands now default to paper and print a notice on stderr. Add `PM_BOT_LIVE=true` to your `.env` (or re-run `pmbot init`) to keep live as the default. `pmbot cancel --all` still cancels the live orders without `--live`.

### Research Budget

Each research run is one LLM call with web search, billed by your provider. Reports are cached with tiered TTLs based on time to the market's end date (≤ 24h → 1h, ≤ 7d → 6h, else `research.max_age_hours`). A cached report also goes stale when the market has moved more than `research.max_price_move` (5pp) since it was made: the bot researches it again, and `analyze` shows why. Past the daily cap the stale report is still shown, with a warning. Use `--refresh` to force a fresh report. Cap the runs per UTC day with `config research.daily_limit <n>`; past the cap, `scan` falls back to cached reports. Claude requests opt into server-side refusal fallbacks (`fallbacks: "default"`).

The evidence grade is the model's own, so pmbot checks it against what the run actually had (`research/evidence.py`): whether any web search results came back (Claude's server-side search, or Tavily for other providers), and which cited sources were among them. A grade of A or B is capped at C when there were no web results, or when none of the cited sources was among the results; C lowers the Kelly multiplier to `risk.kelly_multiplier_uncertain`. The report keeps `evidence_mode` (`web` / `none`), `web_results`, `unverified_sources` and `evidence_grade_reported` (the grade before the cap), and `analyze` shows the cap among the normalization notes. A model cannot set these fields itself. When every Tavily search of a run fails, the run fails and no forecast is made; a rejected Tavily key or a spent credit limit stops research for the scan and is charged nothing. An LLM account error (rejected key, no credit, model not available, daily quota used up) stops it too, for every provider.

**Tavily searches.** Two per market: the question over the last month, and the event's latest news over the last week. Pages that carry the crowd's price are left out: prediction markets, bookmakers, pages with the market's own slug in their address, and titles that state odds. In the text of the others, the sentences that state a market or bookmaker price are cut before the model reads it, and a page mostly about prices is left out whole. The report keeps how many `sentences` were cut, and how many results were dropped for their text or title (`pages`) or for their address (`sites`), in `search_cuts`. The filter does not catch everything ("traders see a 62% chance" stays), so `analyze` still warns when the answer itself cites a price. It covers Tavily only: Claude's own web search returns pages pmbot cannot read. News says little about a price that moves by the minute, so forecasts on markets such as "will Bitcoin reach X this week" stay weak.

Without `TAVILY_API_KEY`, OpenAI-compatible research has no web results, so it never grades above C.

Two more caps count what research actually costs: `research.max_llm_calls_per_day` (250) and `research.max_web_searches_per_day` (400). Before a run starts, pmbot checks that its worst case fits what is left today (a Claude research call can continue up to 4 times and search up to 8 times); a run that might not fit is refused, never cut off midway. What each run used is recorded. A failed run is charged its worst case, because what it used is unknown, and its reason is kept: `research_usage.error` and a `RESEARCH_FAILED` audit. `pmbot run --status` lists today's failures, so a cron run that fails leaves more than a spent budget. `research.daily_limit` keeps counting markets.

A **busy provider** (429 per minute or from an overloaded provider, 503, Anthropic's 529) is waited for: the LLM request is sent again after 15, 30 and 60 seconds, or after the provider's own `Retry-After` up to 120. The web searches are not repeated. All parallel runs share the wait, and all waits of one scan or runtime cycle together take at most 5 minutes. When that was not enough, the run fails and no further market is started in that scan or cycle, so it costs no more searches. `RESEARCH_WAITED` and `RESEARCH_FAILED` audits say how often and how long a run waited. pmbot never switches to another model by itself.

An **account error** is different: missing credentials, a rejected key (401/403), an unknown model (404) or a spent credit balance fail every run alike. The API refused the request before doing any work, so such a run is charged nothing (`charged = 'rejected'`). A scan stops research at the first one and uses cached reports for the rest. Before any research call, a free check (`models.retrieve`) catches most of these up front. A `RESEARCH_BLOCKED` audit is written, and `pmbot run --status` shows `⛔ Research blocked: <reason>` until a research run succeeds again. With Claude Opus/Sonnet 5.6, a response whose output never matched the JSON schema (`schema_enforcement_failed`) is discarded and sent again once.

### Research roles

`research.mode` is `single` by default. `pmbot config research.mode roles` turns on an experiment (roadmap: `docs/roadmap/v0.9-research-roles.md`): multi-role research is a hypothesis to test against resolved forecasts, not an upgrade assumed to be better. A roles run makes three calls:

| Role | Returns |
|---|---|
| Researcher | The forecast, exactly as in `single` (same prompt). **The only source of the probability.** |
| Resolution analyst | Risk flags only: `ambiguous_wording`, `unverified_condition`, `oracle_or_dispute_risk`, `question_mismatch`, each `low`/`medium`/`high`. No web search, no probability. |
| Adversarial reviewer | Counter-evidence only: `counter_evidence`, `weak_assumption`, `failure_condition`, `unresolved_counterargument`, each `weak`/`moderate`/`strong`, with a source URL checked against the searches: found by the reviewer, a source the forecaster cited (and found), or not found in any search. Sees the researcher's answer, never the market price. |

The results are combined in Python, with no fourth model. A policy table (`research/role_policy.py`, hashed into each report) maps each flag or item to an effect that can only tighten: `display_only`, widen the range used for sizing, the uncertain Kelly multiplier, or no AI sizing. Anything not in the table is display-only. **In this version every entry is `display_only`**: the roles are recorded and shown in `analyze`, and change no size. A roles report missing a role (a call failed) is still stored and shown, but AI orders refuse it. The cache never returns a report of the other mode. A roles run uses about three times the calls, which the caps above make visible.

**Comparing the modes.** Whether roles do better is answered on paired forecasts, never on single runs: one run of the same prompt can differ from the next by several points. Set `research.ab_fraction` (0 = off, the default) to sample that share of the research runs that happen anyway (`analyze`, `review --refresh`, `scan`). The draw is made before research, so it cannot depend on the edge. A sampled market is also researched in the other mode, on the same market snapshot, with the same provider and model. That second report is a **shadow**: stored and evaluated, but never cached, sized, alerted on or counted toward `research.daily_limit`; it counts toward the call and search caps and only starts when its worst case fits. Memory is in neither prompt.

`pmbot backtest --mode ab` scores the pairs: Brier and log-loss differences roles − single (negative = roles better) with event-clustered 95% intervals (none below 30 events), the first and second half of the sample, outcome balance, coverage per mode (a missing or incomplete arm counts against it), cost per forecast per mode, calibration per arm, and breakdowns by category and resolution complexity (the resolution analyst's medium/high flags). Only pairs made under the current prompt and policy hashes are scored; others are counted apart. While every policy entry is `display_only` both arms use the same researcher prompt, so the difference measures run-to-run noise (the noise floor). The report never decides: changing the default follows the rule written in `docs/roadmap/v0.9-research-roles.md` §9. The regular forecast evaluation and forecast memory leave shadows out.

**Fixed reads.** Looking at the comparison again and again until it crosses the line would make the line meaningless (§9.7). `pmbot backtest --mode ab --record` keeps the run as a recorded read, at most one per `research.ab_read_every_days` (30); a run that is not due, or has no scored pair yet, is shown but not recorded. Only recorded reads count toward §9. The report lists the reads made under the current hashes, how many crossed the §9.1 line (Brier CI below 0, log loss not worse), and whether the direction held across them. A single read that crosses the line does not count.

### Runtime Settings

```bash
pmbot config                              # List all settings
pmbot config risk.kelly_multiplier        # Get a value
pmbot config risk.kelly_multiplier 0.3    # Set a value
```

Two commands can write different settings at the same time and both changes are kept. A setting that affects trading waits up to 15 s for a BUY in progress; if that BUY takes longer, nothing is written and the command says so. A file edited by hand takes no lock, so use `pmbot config`, and `kill` in an emergency.

| Setting | Default | Description |
|---------|---------|-------------|
| `risk.kelly_multiplier` | `0.5` | Kelly fraction (0.5 = half-Kelly) |
| `risk.max_position_pct` | `0.1` | Max share of bankroll per position |
| `risk.min_edge_threshold` | `0.05` | Minimum edge to size a trade |
| `risk.max_spread` | `0.05` | Max bid/ask spread (liquidity gate) |
| `risk.min_volume_24h` | `1000` | Min 24h volume in dollars (liquidity gate) |
| `risk.max_per_category` | `3` | Max positions per category |
| `risk.max_positions` | `10` | Max concurrent open positions |
| `risk.max_drawdown` | `0.2` | Max drawdown before the gate and circuit breaker block buys |
| `risk.max_mark_age_seconds` | `300` | The paper account's value uses position marks no older than this; an older one is fetched again |
| `risk.max_edge` | `0.3` | Larger model–market gaps fail the sanity gate |
| `risk.min_market_prob` / `risk.max_market_prob` | `0.03` / `0.97` | Near-certain markets fail the sanity gate |
| `risk.daily_loss_limit` | `200` | Daily loss limit in dollars (circuit breaker) |
| `mandate.max_shares_per_order` | `500` | Hard cap on shares per order |
| `mandate.max_notional_per_order` | `100` | Hard cap on dollars at risk per order |
| `mandate.max_daily_loss` | `50` | Hard cap on realized loss per day, net of fees |
| `mandate.max_total_exposure` | `500` | Hard cap on dollars in open positions + unfilled buy orders, per account (live: read from the wallet and the exchange, resolved/redeemable positions excluded; unreadable → buys refused) |
| `mandate.kill_switch` | `false` | Kept for older installs: `true` also turns the switch on. Setting it runs `kill` or `resume` |
| `research.effort` | `high` | Claude effort level (`low` … `max`) |
| `research.search` | `provider` | Where Claude's web results come from. `provider`: Anthropic's web search tool, paid per search. `tavily`: two Tavily searches put in the prompt (needs `TAVILY_API_KEY`), much cheaper with a small model. Other models always use Tavily |
| `research.tavily_depth` | `advanced` | Tavily search depth: `advanced` (2 credits a search) or `basic` (1). A market takes two searches |
| `research.daily_limit` | `50` | Markets researched per UTC day, whatever `research.mode`. Held refreshes of the runtime are not counted; 0 = no research at all |
| `research.mode` | `single` | `single` (one research call) or `roles` (researcher + resolution analyst + adversarial reviewer; see [Research roles](#research-roles)) |
| `research.max_llm_calls_per_day` | `250` | Provider calls per UTC day, continuations included; a run is refused before it starts if its worst case would not fit |
| `research.max_web_searches_per_day` | `400` | Web searches per UTC day (Claude `web_search` uses, Tavily queries), same rule |
| `research.ab_fraction` | `0` | Share of research runs also run in the other mode as a shadow, for `backtest --mode ab` (0 = off) |
| `research.ab_read_every_days` | `30` | `backtest --mode ab --record` keeps at most one fixed read per this many days |
| `runtime.scan_limit` | `20` | `run --paper`: markets per scan |
| `runtime.closing_within_days` | `30` | `run --paper`: scan only markets closing within this many days (0 = all). Resolutions arrive sooner, but the evaluations then describe short-dated markets only |
| `runtime.alerts` | `true` | `run`: send Telegram alerts when they are set up in `.env`. The heartbeat is not affected |
| `runtime.backup_keep` | `14` | `run`: daily database backups kept (0 = make none, delete none) |
| `runtime.expected_interval_min` | `60` | `run --status`: how often the runtime is scheduled; no ok run within twice this is flagged as missed |
| `runtime.active_hours` | `""` | `run --status`: local hours the runtime is scheduled, e.g. `8-17` (both included, may wrap midnight; empty = every hour). Only time inside them counts toward a missed run |
| `research.max_age_hours` | `24` | Research cache TTL ceiling |
| `research.max_price_move` | `0.05` | Re-research a cached report once the market moved more than this |
| `history.enabled` | `true` | Record point-in-time forecast, decision, scan and resolution events |
| `risk.max_book_age_seconds` | `30` | An order book older than this is not used to size |
| `risk.max_snapshot_age_seconds` | `300` | A risk snapshot older than this never approves a buy |
| `risk.wallet_index_lag_seconds` | `300` | Live buys this recent count toward total exposure even before the wallet shows them |
| `orders.unknown_grace_seconds` | `120` | `sync` marks an order whose submission timed out as rejected once the exchange shows no trace of it after this long, in two readings at least 30 seconds apart |
| `orders.max_sync_age_seconds` | `600` | A live buy needs a clean `sync` at most this old |
| `live.dedicated_wallet` | `false` | Set it to `true` when only pmbot uses the wallet: `sync` then turns the kill switch on when it finds an open order or a position pmbot did not make |
| `live.max_total_loss` | `0` | Dollars. `sync` turns the kill switch on when the live account has lost this in all, open positions at their current value (0 = off) |
| `orders.auto_sync` | `true` | A live buy runs `sync` itself when the last one is too old or not clean (off: the buy is refused instead) |
| `risk.max_quote_gap` | `0.02` | Warn when the Gamma quote and the CLOB best ask differ by more |
| `shadow.enabled` | `true` | Open a shadow position for every `analyze` decision that passes the gates (needs `history.enabled`) |
| `history.book_levels` | `5` | Order-book levels per side kept in a snapshot (`0` = no book snapshots) |
| `research.max_range_width` | `0.2` | A plausible range wider than this sizes at the uncertain Kelly multiplier |
| `research.max_method_spread` | `0.25` | Method estimates further apart than this → "methods disagree" |
| `risk.kelly_multiplier_uncertain` | `0.25` | Kelly fraction for uncertain estimates (never above `risk.kelly_multiplier`) |
| `review.min_hold_edge` | `0.02` | Below this hold edge, `review` says REASSESS |
| `review.exit_edge_buffer` | `0.01` | `review` says EXIT once selling beats holding by more than this |
| `review.ending_soon_hours` | `24` | `review` says WATCH this close to the expected end |
| `model` | *(empty)* | Overrides `DEFAULT_MODEL` when set |
| `scan.interval` | `60` | `watch --scan` interval in minutes |
| `scan.limit` | `25` | Markets per scan |
| `scan.min_liquidity` | `10000` | Liquidity floor for scans |
| `alerts.min_edge` | `0.05` | Minimum edge to raise an alert |
| `paper.bankroll` | `1000` | Starting paper balance (and the sizing bankroll without a wallet) |
| `autonomy.paper` | `false` | `run --paper` opens and closes paper positions on its own (exits, entries); see [Autonomous paper trading](#autonomous-paper-trading-autonomypaper) |
| `autonomy.evidence_plan` | (empty) | SHA-256 of the approved evidence plan; empty = every epoch is a rehearsal |
| `autonomy.max_entries_per_cycle` | `2` | Entries per cycle (filled, partial or pending) |
| `autonomy.max_entries_per_day` | `5` | Entries per UTC day |
| `autonomy.max_open_positions` | `10` | Open positions the runtime opened |
| `autonomy.max_held_refreshes_per_day` | `6` | Research runs per UTC day on markets the runtime holds, on top of `research.daily_limit` |
| `autonomy.max_entry_slippage` | `0.02` | How far above its first limit price an entry may be sized again when the book moves |
| `autonomy.min_net_edge` | `0.05` | Minimum net edge at the walked VWAP for an entry (the larger of this and `risk.min_edge_threshold`) |
| `autonomy.max_prepare_age_seconds` | `5` | A runtime order whose book is older than this at commit is refused and prepared once more |
| `autonomy.max_exit_slippage` | `0.02` | A runtime sell is refused when the walked VWAP is more than this below the review's ("book moved") |

## Architecture

The CLI talks to two external services: Polymarket (Gamma market data, the CLOB order book, and signed orders, all through `polymarket-client`) and your LLM provider (research with web search). Results are cached in a local SQLite database to minimize API calls and research spend.

```text
search / market / book ──► polymarket/public.py ──► Polymarket Gamma + CLOB (read)
analyze / scan ──► research/ (LLM + web search, never sees the price) ──► edge
              ──► risk/kelly.py ──► risk/gate.py (6 checks)
buy / sell / agent ──► trading/orders.py: mandate · kill switch · circuit breaker
                   ──► polymarket/trading.py (signed) or the paper ledger ──► SQLite
settle / calibration / backtest ──► eval/
```

### LLM Providers

Default model is `claude-sonnet-5-6` (half Opus's price per token). Changing the model splits forecast and A/B data, so pick one before a long paper run. Switch with `--model`, `DEFAULT_MODEL`, or `pmbot config model <id>`.

| Prefix | Provider |
|--------|----------|
| `claude-` | Anthropic |
| `gpt-` / other | OpenAI |
| `gemini-` | Google |
| `grok-` | xAI |
| `ollama:` | Ollama (local) |

### Development

```bash
.venv/bin/pip install -e '.[dev]'
.venv/bin/pytest                   # Run tests
.venv/bin/ruff check src tests     # Lint
.venv/bin/mypy src                 # Type checking
```

Package layout (`src/pmbot/`): `polymarket` (SDK adapter + normalization), `research` (providers, edge), `risk` (Kelly, gate, mandate, circuit breaker), `trading` (order chokepoint, bankroll), `arb` (event basket research, no orders), `memory` (point-in-time forecast recall), `eval` (settlement, Brier, log loss, backtest, forecast evaluation, calibration), `history` (point-in-time events and order-book snapshots), `commands`, `cli`, `agent`, `setup`, `db`, `llm`, `utils`. See `AGENTS.md` for repository guidelines.

## Telemetry

This app collects **no telemetry**. The only network calls go to Polymarket, your LLM provider, and (if configured) Tavily.

## Documentation

See the [User Guide](GUIDE.md) for detailed usage instructions, examples, and tips.

A Vietnamese deep-dive of the original Kalshi bot and the porting decisions is in [docs/PHAN-TICH-KALSHI-BOT.md](docs/PHAN-TICH-KALSHI-BOT.md).

Audits of external repositories pmbot learns from (what was taken, what was not, and why) are in [docs/references/](docs/references/README.md); planned work per version is in [docs/roadmap/](docs/roadmap/).

## Star History

<a href="https://star-history.dera.page/#Sinhhh/polymarket-cli-trader&type=date&legend=top-left">
 <picture>
   <source media="(prefers-color-scheme: dark)" srcset="https://star-history.dera.page/svg?repos=Sinhhh/polymarket-cli-trader&type=date&theme=dark&legend=top-left" />
   <source media="(prefers-color-scheme: light)" srcset="https://star-history.dera.page/svg?repos=Sinhhh/polymarket-cli-trader&type=date&legend=top-left" />
   <img alt="Star History Chart" src="https://star-history.dera.page/svg?repos=Sinhhh/polymarket-cli-trader&type=date&legend=top-left" />
 </picture>
</a>

## License

MIT License — declared in `pyproject.toml` (no `LICENSE` file is checked in yet).
