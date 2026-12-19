# Polymarket Trading Bot CLI

AI-powered Polymarket trading CLI that finds edge and executes trades — a Python port of [OctagonAI/kalshi-trading-bot-cli](https://github.com/OctagonAI/kalshi-trading-bot-cli) from Kalshi to Polymarket.

Runs deep fundamental research on every market — independent probability estimates, ranked price drivers, catalyst calendars — then computes edge as the spread between model probability and the live order book. Signals are sized using half-Kelly (quarter-Kelly when the estimate is uncertain) and filtered through a 6-gate risk engine, a circuit breaker and a hard mandate / kill switch before a dollar is risked.

Research runs on the LLM you choose: Claude (default `claude-opus-5-5`) with Anthropic's server-side web search, or any OpenAI-compatible model plus Tavily. The model is never shown the market price, so its estimate stays independent.

> ⚠️ Prediction-market trading can lose money. Polymarket is not available in every jurisdiction — check that you are allowed to use it. Start in paper mode with a dedicated, small wallet. Nothing here is financial advice.

## Prerequisites

- **Python ≥ 3.11** (the bot uses the official `polymarket-client` SDK, which requires 3.11+)
  ```bash
  python3 --version
  ```
- One **LLM provider**: Claude via `ant auth login` or `ANTHROPIC_API_KEY`, or OpenAI / Google / xAI / OpenRouter / Ollama. The setup wizard collects these on first run.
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
model claude-opus-5-5 · PAPER mode · type "help" for commands, or just ask a question. Ctrl+D to exit.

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
Prices are an order-book snapshot, gross of fees; a fill is not guaranteed.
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
| `scan` | Research the most active markets and rank them by edge; raises alerts above `alerts.min_edge`. `--dry-run` uses cached research only (free) |
| `edges` | Latest stored edge per market (no research, no cost) |
| `watch <ref>` | Live order-book ticker for one market |
| `watch --scan` | Recurring edge scan every `--interval` minutes |
| `alerts` | Edges above `alerts.min_edge` raised by scans |
| `buy <ref> <shares> [price] [yes\|no]` | Buy shares. With a price: limit order (`0.42` or `42` = 42¢). Without: marketable order capped at touch + slippage (default 2¢) |
| `sell <ref> <shares> [price] [yes\|no]` | Sell shares you hold (paper sells are limited to held shares) |
| `cancel <order_id>` | Cancel a resting order |
| `orders` | Open (resting) orders on the exchange |
| `portfolio` | Balance, positions, P&L, drawdown, circuit breaker, mandate (`--paper` for the paper account; aliases `status`, `positions`) |
| `review` | For each open position in the local ledger: hold, exit, reassess, refresh or settle, from the model's value for the side held vs. what the bids pay now (order-book VWAP). Free by default (cached reports); `--refresh` researches missing or stale reports. Never places an order — EXIT/REASSESS print a suggested `sell` |
| `trades` | Local trade ledger |
| `settle` | Sync resolutions: settle local/paper positions and label edge history with outcomes |
| `calibration` | Brier scores and per-category skill vs the market, from settled positions (reliability buckets included) |
| `backtest` | Score this bot's own recorded edges: resolved vs. outcome, unresolved marked to market |
| `mandate` / `kill [reason]` / `resume` | Hard trading caps (per-order shares/notional, daily realized loss) enforced at order placement, plus an instant halt |
| `config [key] [value]` | List, read or change runtime settings |
| `chat` | Conversational agent with market, research, portfolio and approval-gated trading tools (also the default with no command; alias `ask`) |
| `init` | Launch the setup wizard (`setup` inside the REPL) |
| `help [command]` | Detailed help for a command |

`<ref>` is a market slug, a polymarket.com URL, a condition ID or a numeric market ID. An event slug resolves to the event's most liquid open market.

Learning-loop examples:

```bash
pmbot settle                             # settle resolved positions, label edge history
pmbot calibration --paper                # Brier/skill per category from settled paper positions
pmbot backtest --days 30 --min-edge 5    # score edges recorded in the last 30 days
pmbot backtest --export results.csv      # per-market detail
```

### Flags

| Flag | Description |
|------|-------------|
| `--json` | JSON output for scripts and agents |
| `--refresh` | Force a fresh research run (analyze) |
| `--paper` / `--live` | Use the paper ledger / force live (default follows `PM_BOT_PAPER`) |
| `--yes`, `-y` | Skip confirmation prompts (required for orders in `--json` mode) |
| `--verbose` | Verbose output (market description, performance in portfolio) |
| `--dry-run` | Cached research only — no new research runs (scan, watch --scan) |
| `--scan` | Run the recurring edge scan (watch) |
| `--limit <n>` | Max results to show (search default 20) |
| `--min-edge <pp>` | Minimum edge in percentage points (scan, edges, backtest) |
| `--min-liquidity <usd>` | Liquidity floor (search without a query, scan) |
| `--min-price <c>` / `--max-price <c>` | Price band in cents (backtest, default 5–95) |
| `--days <n>` | Lookback period in days (backtest, default 15) |
| `--closing-within <d>` | Only markets ending within D days (search without a query, scan) |
| `--interval <n>` | Seconds between ticks (watch, default 10) or minutes between scans (watch --scan) |
| `--category <cat>` | Filter by category or tag (search, scan, backtest) |
| `--tag <slug>` | Filter events by tag (events) |
| `--side yes\|no` | Outcome side (book, buy, sell) |
| `--price <c>` | Limit price, as an alternative to the positional price (buy, sell) |
| `--slippage <c>` | Slippage cap for marketable orders (buy, sell; default 2¢) |
| `--model <id>` | LLM for research and chat, e.g. `claude-opus-5-5`, `gpt-…`, `ollama:llama3` |
| `--export <path>` | Export per-market CSV (backtest) |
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
pmbot edges --min-edge 5                 # stored edges, no research
```

### Risk Gates

Every AI-originated trade (`analyze`, the chat agent) must pass all six checks in `src/pmbot/risk/gate.py`:

1. **Kelly** — `f* = (q − c)/(1 − c)` on the side with the larger executable edge (NO ask = 1 − YES bid), × `risk.kelly_multiplier` (0.5), capped at `risk.max_position_pct` (10%), haircut on thin books. The multiplier drops to `risk.kelly_multiplier_uncertain` (0.25) when the report has low confidence, evidence grade C/D, possible market-price anchoring, a plausible range wider than `research.max_range_width` or no range at all, or method estimates that disagree or are missing; `kelly.multiplier_reasons` says which. `kelly.conservative_edge` (the edge at the unfavourable end of the range) only raises a warning.
2. **Liquidity** — spread ≤ `risk.max_spread`, 24h volume ≥ `risk.min_volume_24h`.
3. **Correlation** — ≤ `risk.max_per_category` per category; at most one leg per neg-risk event.
4. **Concentration** — ≤ `risk.max_positions` open positions.
5. **Drawdown** — latest snapshot below `risk.max_drawdown`.
6. **Sanity** — the market is not near-certain (outside `risk.min_market_prob`–`risk.max_market_prob`), and the model's gap to the market is not above `risk.max_edge` (usually a model error, such as a probability for the wrong side).

Independently, at the single order chokepoint (`src/pmbot/trading/orders.py`): the circuit breaker (daily loss / drawdown), the mandate (`mandate.max_shares_per_order`, `mandate.max_notional_per_order`, `mandate.max_daily_loss`) and the kill switch apply to **every** order, manual ones included. An estimate built on evidence grade D is flagged as mostly a prior, and a report that cites market or bookmaker odds (Kalshi, Polymarket, Betfair, sportsbooks, "implied probability" …) is flagged as possibly anchored to the crowd. Both are warnings, not gates; with `--json` they are in `data.warnings` and `data.market_odds_mentions`. A venue name alone (`Polymarket documentation`, `Kalshi's rules`) is not counted: it needs a price cue in the same sentence, and URLs are not scanned.

The adaptive Kelly size is a **recommendation** in `analyze` and the agent's `analyze_market`. A direct `buy` or the agent's `place_order` can still order more shares, up to the mandate caps.

### Known Limitations

- Direct `buy`/`sell` and the agent's `place_order` do not run the six risk gates; only `analyze` does. The mandate, kill switch and circuit breaker do apply to every order.
- The kill switch blocks sells too, so it cannot be used to wind down exposure; `review` marks its suggested sells as blocked while it is on.
- The circuit breaker reads the latest stored risk snapshot, which can be old.
- Live positions not opened through pmbot are not in the local ledger: the concentration gate and `review` do not see them.
- Live partial fills: the ledger is updated only when an order reports `matched`. Until that is fixed, check `pmbot portfolio` before acting on a live `review` suggestion.

### Backtesting

Does the model find real edge? Look back N days at the edges this bot recorded (`analyze`, `scan`, `watch --scan`), and compare what the model said then to what happened.

- **Resolved** — scored against Polymarket resolution (YES = 100%, NO = 0%)
- **Unresolved** — mark-to-market vs the current market probability

**Methodology:**
- The **first** edge recorded per market inside the window is used — what we knew then.
- `--min-edge` filters on |edge| in percentage points (default 0.5pp); `--min-price`/`--max-price` keep tradeable prices only (default 5–95¢).
- Brier scores for model and market, skill score, hit rate with a Wilson 95% CI, and flat-bet P&L per share.

```bash
pmbot backtest                              # 15-day lookback (default)
pmbot backtest --days 30                    # 30-day lookback
pmbot backtest --min-edge 10                # 10pp threshold
pmbot backtest --category Crypto            # filter by category
pmbot backtest --min-price 5 --max-price 95 # tradeable prices only
pmbot backtest --export results.csv         # per-market detail
```

```text
Backtest — 15-day lookback over this bot's own edge history
  Markets        0 (0 resolved, 0 unresolved)
  Brier (model)  --
  Brier (market) --
  Skill score    --
  Hit rate       --
  Flat-bet P&L   +$0.00 per-share sum (ROI --)
```

### Paper Mode

Set `PM_BOT_PAPER=true` in your `.env` (or pass `--paper`) to route orders to the local paper ledger. Marketable paper orders fill at the live touch; limit orders fill only if they cross. Settlement, calibration and backtests score paper positions the same way as live ones. Without a configured private key the bot sizes against a hypothetical `paper.bankroll`.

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

Errors return `"ok": false` with an `error` object containing `code` (`INVALID_ARGS`, `NOT_FOUND`, `ORDER_REJECTED`, `NOT_CONFIGURED`, `BUDGET_EXCEEDED`, `ERROR`) and `message`. Exit code is 0 for success, 1 for failure.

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
| `DEFAULT_MODEL` | Model id; the prefix selects the provider (default `claude-opus-5-5`) |

**Optional:**

| Variable | Description |
|----------|-------------|
| `POLYMARKET_PRIVATE_KEY` | Signer private key (0x + 64 hex) — only for live trading. A placeholder or malformed key disables live trading |
| `POLYMARKET_WALLET` | Funder address (Poly Proxy / Safe from polymarket.com/settings); empty = the signer's Deposit Wallet |
| `POLYMARKET_API_KEY` / `POLYMARKET_API_SECRET` / `POLYMARKET_API_PASSPHRASE` | Reuse existing CLOB API credentials instead of deriving them |
| `PM_BOT_PAPER` | `true` routes orders to the paper ledger |
| `PM_BOT_HOME` | Data directory (default `~/.polymarket-bot`) |
| `OPENAI_API_KEY` | OpenAI |
| `GOOGLE_API_KEY` | Google (Gemini) |
| `XAI_API_KEY` | xAI (Grok) |
| `OPENROUTER_API_KEY` | OpenRouter (multi-model) |
| `OLLAMA_BASE_URL` | Local Ollama (default `http://127.0.0.1:11434`) |
| `TAVILY_API_KEY` | Tavily web search for non-Claude research and the agent |

> **Note:** With a valid private key and `PM_BOT_PAPER` unset, orders are **live** (each still asks for confirmation unless `--yes`).

### Research Budget

Each research run is one LLM call with web search, billed by your provider. Reports are cached with tiered TTLs based on time to the market's end date (≤ 24h → 1h, ≤ 7d → 6h, else `research.max_age_hours`). A cached report also goes stale when the market has moved more than `research.max_price_move` (5pp) since it was made: the bot researches it again, and `analyze` shows why. Past the daily cap the stale report is still shown, with a warning. Use `--refresh` to force a fresh report. Cap the runs per UTC day with `config research.daily_limit <n>`; past the cap, `scan` falls back to cached reports. Claude requests opt into server-side refusal fallbacks (`fallbacks: "default"`).

### Runtime Settings

```bash
pmbot config                              # List all settings
pmbot config risk.kelly_multiplier        # Get a value
pmbot config risk.kelly_multiplier 0.3    # Set a value
```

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
| `risk.max_edge` | `0.3` | Larger model–market gaps fail the sanity gate |
| `risk.min_market_prob` / `risk.max_market_prob` | `0.03` / `0.97` | Near-certain markets fail the sanity gate |
| `risk.daily_loss_limit` | `200` | Daily loss limit in dollars (circuit breaker) |
| `mandate.max_shares_per_order` | `500` | Hard cap on shares per order |
| `mandate.max_notional_per_order` | `100` | Hard cap on dollars at risk per order |
| `mandate.max_daily_loss` | `50` | Hard cap on realized loss per day |
| `mandate.kill_switch` | `false` | Refuse all new orders (`kill` / `resume`) |
| `research.effort` | `high` | Claude effort level (`low` … `max`) |
| `research.daily_limit` | `50` | Research runs per UTC day |
| `research.max_age_hours` | `24` | Research cache TTL ceiling |
| `research.max_price_move` | `0.05` | Re-research a cached report once the market moved more than this |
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

Default model is `claude-opus-5-5`. Switch with `--model`, `DEFAULT_MODEL`, or `pmbot config model <id>`.

| Prefix | Provider |
|--------|----------|
| `claude-` | Anthropic |
| `gpt-` / other | OpenAI |
| `gemini-` | Google |
| `grok-` | xAI |
| `openrouter/` | OpenRouter |
| `ollama:` | Ollama (local) |

### Development

```bash
.venv/bin/pip install -e '.[dev]'
.venv/bin/pytest                   # Run tests
.venv/bin/ruff check src tests     # Lint
.venv/bin/mypy src                 # Type checking
```

Package layout (`src/pmbot/`): `polymarket` (SDK adapter + normalization), `research` (providers, edge), `risk` (Kelly, gate, mandate, circuit breaker), `trading` (order chokepoint, bankroll), `eval` (settlement, Brier, backtest, calibration), `commands`, `cli`, `agent`, `setup`, `db`, `llm`, `utils`. See `AGENTS.md` for repository guidelines.

## Telemetry

This app collects **no telemetry**. The only network calls go to Polymarket, your LLM provider, and (if configured) Tavily.

## Documentation

See the [User Guide](GUIDE.md) for detailed usage instructions, examples, and tips.

A Vietnamese deep-dive of the original Kalshi bot and the porting decisions is in [docs/PHAN-TICH-KALSHI-BOT.md](docs/PHAN-TICH-KALSHI-BOT.md).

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
