# Polymarket Trading Bot CLI — User Guide

AI-powered prediction market terminal for [Polymarket](https://polymarket.com). Ask natural language questions, research markets, and trade — all from your terminal.

---

## Getting Started

### Prerequisites

- **Python ≥ 3.11** — required. The bot uses the official `polymarket-client` SDK ([Polymarket/py-sdk](https://github.com/Polymarket/py-sdk)), which needs 3.11+.
  ```bash
  python3 --version
  ```
- At least one **LLM provider**: Claude (default) via `ant auth login` or `ANTHROPIC_API_KEY`, or OpenAI, Google, xAI, or a local Ollama
- Optional: a **Polymarket** wallet private key for live trading (use a dedicated wallet with limited funds)
- Optional: a **Tavily** key for web research with non-Claude models

Searching, market data, research and paper trading need **no wallet**.

### Setup

```bash
git clone https://github.com/Sinhhh/polymarket-cli-trader.git
cd polymarket-cli-trader
python3 -m venv .venv
.venv/bin/pip install -e .
.venv/bin/pmbot
```

The setup wizard runs automatically on first launch and writes your API keys to `~/.polymarket-bot/.env` (mode 0600). Run it again any time with `pmbot init` (or `setup` inside the REPL).

Other ways to run it:

```bash
pipx install .     # from the clone; then just `pmbot` (or `polymarket-bot`)
```

For development:

```bash
.venv/bin/pip install -e '.[dev]'
.venv/bin/pytest
```

### Where things live

- **Config, research cache, SQLite DB, REPL history:** `~/.polymarket-bot/` (`config.json`, `polymarket-bot.db`, `history`). Override the directory with `PM_BOT_HOME`.
- **API keys (`.env`):** `~/.polymarket-bot/.env`. A `.env` in the current directory takes precedence (dev override).

### Environment Variables

| Variable | Required | Description |
|---|---|---|
| `ANTHROPIC_API_KEY` | One of these | Anthropic (Claude) API key — or sign in with `ant auth login` instead |
| `OPENAI_API_KEY` | One of these | OpenAI API key |
| `GOOGLE_API_KEY` | One of these | Google (Gemini) API key |
| `XAI_API_KEY` | One of these | xAI (Grok) API key |
| `OLLAMA_BASE_URL` | No | Ollama endpoint (default `http://127.0.0.1:11434`) |
| `DEFAULT_MODEL` | No | Model id; its prefix picks the provider (default `claude-sonnet-5-6`) |
| `POLYMARKET_PRIVATE_KEY` | For live trading | Signer private key, `0x` + 64 hex characters |
| `POLYMARKET_WALLET` | No | Funder address (Poly Proxy / Safe from polymarket.com/settings); empty = the signer's Deposit Wallet |
| `POLYMARKET_API_KEY` / `_SECRET` / `_PASSPHRASE` | No | Reuse existing CLOB API credentials instead of deriving them |
| `POLYMARKET_RELAYER_API_KEY` / `POLYMARKET_RELAYER_API_KEY_ADDRESS` | No | Only for `pmbot approve --amount` / `--revoke`, unless the wallet is an EOA: Polymarket's relayer sends those transactions. Create the key at polymarket.com → Settings → API Keys → Relayer API Keys; the address is the one that owns it |
| `PM_BOT_LIVE` | For live by default | `true` makes live trading the default (needs a valid private key); otherwise pass `--live` per command |
| `PM_BOT_PAPER` | No | `true` forces the local paper ledger (no real money), even with `PM_BOT_LIVE=true` |
| `PM_BOT_HOME` | No | Data directory (default `~/.polymarket-bot`) |
| `TAVILY_API_KEY` | No | Web search for non-Claude research and the agent |

*Live trading is opt-in: every command, including the trade `analyze` offers, defaults to paper unless you pass `--live` or set `PM_BOT_LIVE=true`. With no key, a placeholder or a malformed key, live trading is disabled (with a warning) and `--live` is refused. Upgrading from a version that traded live whenever a key was set: add `PM_BOT_LIVE=true` (or re-run `pmbot init`) to keep live as the default.*

---

## How It Works

The bot runs an **AI agent loop** (up to 12 iterations per question) that can reason, call tools, inspect results, and call more tools before delivering a final answer. With Claude it also searches and reads the web server-side. You interact via two modes:

1. **Natural language** — type any question and the agent researches it using its tools
2. **Commands** — type a command (with or without a leading `/`) to run it directly (see below)

Research behind `analyze` and `scan` never sees the market price: the model forms an independent probability, and the bot compares it with the order book afterwards.

Research also runs only **before the event**. Once a match has started (sports markets publish the start time), the scheduled end has passed, or a result is proposed or disputed, `analyze` refuses with `RESEARCH_BLOCKED`, even with `--refresh` or a cached report, and `scan` skips the market. `review` still shows such positions, but will not research them again.

### Switching Models

Pick the model with `pmbot config model <id>` (persists across sessions), `DEFAULT_MODEL` in `.env`, or `--model <id>` for one run. The prefix selects the provider: `claude-` Anthropic, `gemini-` Google, `grok-` xAI, `ollama:` local Ollama, anything else OpenAI. The REPL banner shows the active model.

---

## Commands

Commands bypass the AI agent and call Polymarket (and, for `analyze`/`scan`, your LLM) directly. In the REPL type them bare or with `/`; from the shell, prefix with `pmbot`.

| Command | Description | Example |
|---|---|---|
| `help [command]` | Show all commands, or one command's usage | `/help analyze` |
| `search [query]` | Find open events by keyword, most-traded first; no query lists top markets | `/search crypto` |
| `search <event-slug>` | List one event's markets | `/search bitcoin-above-on-december-18-2026` |
| `events [event-slug]` | Top events (`--tag`), or one event's outcome ladder | `/events --tag esports --limit 10` |
| `market <ref>` | Market detail card | `/market cfb-uconn-flatl-2026-12-18-total-67pt5` |
| `book <ref>` | Order book depth (best first) | `/book <slug> --side no --limit 5` |
| `history <ref> [interval]` | YES price sparkline (`1h 6h 1d 1w 1m max`) | `/history <slug> 1w` |
| `analyze <ref>` | Research → range and method estimates → edge → half- or quarter-Kelly → 6 risk gates; offers the trade if all pass | `/analyze <slug> --refresh` |
| `scan` | Research the most active markets and rank by edge | `/scan --limit 15 --min-edge 5` |
| `edges` | Stored edges, no research | `/edges --min-edge 5` |
| `watch <ref>` | Live order-book ticker (Ctrl+C stops) | `/watch <slug> --interval 5` |
| `watch --scan` | Recurring edge scan | `/watch --scan --interval 30` |
| `alerts` | Edges raised by scans | `/alerts` |
| `buy <ref> <shares> [price] [yes\|no]` | Buy shares (limit with a price, marketable without) | `/buy <slug> 10 42 yes` |
| `sell <ref> <shares> [price] [yes\|no]` | Sell shares you hold | `/sell <slug> 10 45 yes` |
| `cancel <order_id>` / `cancel --all` | Cancel one resting order, or every open order | `/cancel 0xabc…` |
| `orders` | Resting (open) orders on the exchange | `/orders` |
| `sync` | Reconcile live orders, fills and wallet positions with the exchange | `/sync` |
| `portfolio` | Balance, positions, P&L, drawdown, circuit breaker | `/portfolio --paper` |
| `review` | Hold / exit / reassess for each open position (free; never trades) | `/review --paper` |
| `trades` | Local trade ledger | `/trades --paper --limit 20` |
| `settle` | Settle resolved positions, label edge history | `/settle` |
| `calibration` | Brier scores and skill vs. the market | `/calibration --paper` |
| `backtest` | Score the bot's own recorded edges, (`--mode forecast`) its research reports as forecasts, (`--mode kelly`) sizing policies on recorded decisions, or (`--mode exits`) exit rules vs. holding | `/backtest --mode exits` |
| `mandate` / `kill [reason]` / `resume` | Hard order caps and the kill switch (refuses buys; sells and cancels work) | `/kill news pending` |
| `config [key] [value]` | List, read or change settings | `/config risk.kelly_multiplier 0.3` |
| `init` / `setup` | Setup wizard | `/setup` |

Aliases: `status` and `positions` → `portfolio`, `show` → `market`, `orderbook` → `book`, `ask` → `chat`.

**Trade confirmation:** `buy` and `sell` always show the order and ask `Place this order? [y/N]` before executing. `--yes` skips the prompt (required for orders in `--json` mode).

**Price format:** `0.42` or `42` both mean 42¢ = $0.42 = 42% implied probability. Without a price, the order is marketable and capped at the touch ± `--slippage` (default 2¢).

---

## Discovery & Research

Discovery commands read Polymarket's public APIs through `polymarket-client` and need no keys. `analyze` and `scan` add LLM research: each report is cached in SQLite with a TTL that shrinks as the market nears its end date (≤ 24h → 1h, ≤ 7d → 6h, else `research.max_age_hours`), refreshed early once the market moves more than `research.max_price_move` (5pp) since the report, and runs are capped per UTC day by `research.daily_limit`.

### `/search`

With a query, results are open **events** matching keywords, most-traded first, read across as many result pages as `--limit` needs. Pass an event slug or URL to list that event's markets. Without a query, it lists top **markets** by 24h volume.

```bash
# Events, then one event's markets
pmbot search crypto
pmbot search esports --limit 40
pmbot search what-price-will-bitcoin-hit-in-december-2026

# Top markets, ending within a week, with a liquidity floor
pmbot search --closing-within 7 --min-liquidity 10000 --limit 20

# Filter events by category/tag text
pmbot search election --category Politics
```

Slug columns are never truncated, so you can copy them. A slug copied with a trailing `…`, or a prefix of at least 8 characters, resolves when it matches exactly one slug; otherwise the bot lists the candidates.

Flags: `--limit <n>`, `--category <text>`, `--min-liquidity <usd>` and `--closing-within <days>` (the last two for the no-query market list).

### `/events` — outcome ladders

A Polymarket **event** groups one or more yes/no markets (e.g. "Bitcoin above ___ on December 18?" with one market per strike). `events <slug>` shows the ladder sorted by YES probability and the sum of YES prices — far from 100% means the outcomes are not exclusive or the books are thin.

```bash
pmbot events                                   # top events by 24h volume
pmbot events --tag esports --limit 10          # by tag slug
pmbot events bitcoin-above-on-december-18-2026 # outcome ladder
```

### `/market`, `/book`, `/history`

```bash
pmbot market <ref> --verbose          # adds the resolution text
pmbot book <ref> --side no --limit 5  # NO book, 5 levels
pmbot history <ref> 1d                # sparkline with low/high
```

The market card shows the YES probability (midpoint, or last trade when the spread is above 10¢), bid/ask/spread, 24h change, volume, liquidity grade, tick size, minimum order size, neg-risk flag and protocol version.

### `/analyze`

```bash
pmbot analyze <ref> --paper
pmbot analyze https://polymarket.com/event/<event-slug>/<market-slug> --refresh
```

The report shows the model probability with its plausible range (a judgement of uncertainty, not a calibrated interval), confidence and evidence grade A–D, the market price, the edge in percentage points, a summary, the three method estimates (base rate, decomposition, evidence), what would change the model's mind, base rate, top drivers, catalysts, resolution notes and sources. Then it sizes the trade on the CLOB order book of the side it would buy: it walks the asks to the log-optimal share count, then applies the multiplier. The `CLOB:` line shows the best ask, the VWAP over the levels used and the limit price; without both books, no size is given. The multiplier is half-Kelly, or quarter-Kelly when the estimate is uncertain (low confidence, evidence C/D, possible anchoring, a range wider than 20pp or none, methods that disagree or are missing; the `Multiplier` line says which) — and runs six risk gates:

1. **kelly** — the size is positive and within `risk.max_position_pct` of the bankroll
2. **liquidity** — spread and 24h volume
3. **correlation** — positions per category, one leg per neg-risk event
4. **concentration** — total open positions
5. **drawdown** — latest snapshot below `risk.max_drawdown`
6. **sanity** — the market is not near-certain (3–97%), and the model's gap to the market is not above `risk.max_edge` (30pp), which is usually a model error

Warnings appear when the evidence grade is D (the estimate is mostly a prior), when the methods disagree or some are missing, when the report has no range, when the edge does not hold at the unfavourable end of the range, when the bot had to fix the report's numbers, when the sanity gate fails, when the probability contradicts the report's own drivers, when the report cites market or bookmaker odds (possible anchoring), or when a stale report could not be refreshed because the daily budget is used up. With `--json` they are in `data.warnings`. When a cached report was replaced because the market moved, the `Report` line says so (`fresh (re-researched: market moved +7.0pp …)`). In the REPL, `analyze` offers to place the recommended trade only when every gate passes.

### `/scan`, `/edges`, `/alerts`

```bash
pmbot scan --limit 15 --min-edge 5 --category Sports
pmbot scan --dry-run          # re-rank cached research only (free)
pmbot edges --min-edge 5      # latest stored edge per market
pmbot alerts                  # edges above alerts.min_edge from scans
```

`scan` skips near-certain markets (outside 3–97%), researches the rest in parallel, and falls back to cached reports once the daily budget is used. Edges above `risk.max_edge` are marked `!` and never raise an alert; edges from reports that cite market or bookmaker odds are marked `*`. Cached reports are reused only while fresh: not expired and the market has not moved more than 5pp.

### `/watch`

```bash
pmbot watch <ref> --interval 5           # live YES book every 5 s
pmbot watch --scan --interval 30         # edge scan every 30 min
pmbot watch <ref> --json                 # NDJSON, one object per tick
```

### `/review`

```bash
pmbot review --paper          # free: cached reports only
pmbot review --paper --refresh   # research the positions whose report is missing or stale
pmbot review --live --json
pmbot review --paper --record    # also record a shadow observation per position
```

For each open position in pmbot's local ledger, `review` compares the model's probability for the side you hold with what the bids would pay now: the order-book VWAP for as many shares as the bids can absorb (`fills 30/100` when they cannot take it all). Holding is worth the model probability per share at resolution; selling is worth the VWAP. The first matching action wins:

| Action | When |
|---|---|
| `UNKNOWN` | the market could not be fetched (the reason is shown) |
| `SETTLE` | resolved — run `pmbot settle` |
| `WAIT RESOLUTION` | closed, outcome not final |
| `RESEARCH` / `REFRESH` | no report, or the report is stale |
| `NO EXIT LIQUIDITY` | no bids for your side |
| `EXIT` | selling beats holding by more than `review.exit_edge_buffer` (1pp) |
| `REASSESS` | holding is worth less than `review.min_hold_edge` (2pp) more than selling — not "take profit": the position may be at a loss |
| `WATCH` | within `review.ending_soon_hours` (24h) of the expected end |
| `HOLD` | otherwise; `HOLD ⚠` when the edge is gone at the low end of the range |

`review` never places an order. EXIT and REASSESS print a suggested `pmbot sell … --paper|--live --slippage 0.02`: a marketable order priced from a fresh book when you run it, with the mode always spelled out. The kill switch does not block sells, so the suggestion stays usable while it is on. Figures are a book snapshot, gross of fees. Live positions not opened through pmbot, and fills after an order was placed, enter the ledger when you run `pmbot sync` — run it before acting on a live suggestion.

`--record` turns a review into a **shadow review**. It records one observation per position: the report, probability and range for the side held, hold edge, action, how many shares the bids absorb, the 2¢ slippage assumption and any data problems. It also writes the book it used to the day's snapshot file. It still never trades, and without `--record` nothing is written. Repeated runs are kept and linked; a run where nothing moved is marked `unchanged_since_prev`. Run it by hand, or from cron (see README, "Historical Data"): it is the raw material for comparing exit rules with holding to resolution later.

`--shadow` reviews the **shadow portfolio** instead of your ledger: one hypothetical position per market for every `analyze` that passed the risk gates, sized as recommended and entered at the recommended VWAP. It covers every signal, not just the ones you bought, so exit studies are less biased by your own choices. It never trades and suggests no sells. The footer sums open positions and, once `settle` has seen markets resolve, the hold-to-resolution P&L. Use `pmbot review --shadow --record` on a schedule to collect the data; `config shadow.enabled false` turns it off.

### Learning loop

```bash
pmbot settle                  # settle resolved positions, label edge history, record verified outcomes
pmbot calibration --paper     # Brier (model vs market), skill, reliability buckets
pmbot backtest --days 30 --min-edge 5 --export results.csv
pmbot backtest --mode forecast            # forecast quality over 180 days
pmbot backtest --mode forecast --export forecasts.csv
```

- **`backtest` (signals):** uses the **first** edge recorded per market in the window, i.e. what the bot knew then. Resolved markets score against the outcome. Flat-bet P&L counts resolved signals only; open ones marked to today's price are shown separately, as an estimate.
- **`backtest --mode forecast`:** treats each research report as one forecast, so reuse by `analyze`/`scan` does not count twice. It reports:
  - Brier and log loss;
  - the model against the market price at the time of the report;
  - a calibration table and breakdowns (category, evidence grade, confidence, provider, model, horizon);
  - range diagnostics (aggregate, not a coverage rate).

  It refuses to score forecasts made after the market closed, after the event started or after its scheduled end, since research then may have seen the result. It also warns when the sample is too small to mean anything.
- **`backtest --mode kelly`:** replays every recorded `analyze` decision on the order book recorded with it, in time order, under six sizing policies, each with its own `paper.bankroll`:
  - pmbot's own adaptive multiplier;
  - full, half and quarter Kelly;
  - Kelly at the unfavourable end of the range;
  - a flat 2% stake.

  Each holds to resolution, gross of fees. The table compares P&L, ROI, final equity, ln(growth) and max drawdown. It ignores the mandate, the circuit breaker and exits, and says when the sample is too small.
- **`backtest --mode exits`:** takes the observations `review --record` and `review --shadow --record` kept for each position. It asks whether selling on a rule would have beaten holding to resolution. The rules are:
  - pmbot's own EXIT, and EXIT or REASSESS;
  - hold edge below 0 or below −5pp;
  - hold edge below 0 at the unfavourable end of the range.

  A rule sells what the recorded bids absorb, at their VWAP, and holds the rest. Shadow, paper and live positions are reported apart. Fees, the sell's 2¢ slippage cap and the gap between reviews are not modelled.
- **Not trading performance:** the signals and forecast figures include no spreads, fees, sizing, fills or exits. A good score is not proof of profit.

Data for later backtests is collected as you go (`config history.enabled false` turns it off):
- research, `analyze` decisions, scan signals and verified resolutions go to the local database;
- order books from `analyze` and `review --record` go to `~/.polymarket-bot/snapshots/` (one JSONL file per UTC day; delete old days by hand).

---

## Natural Language Queries

Anything that is not a command goes to the AI agent, which chains the tools below automatically.

### Example Queries

**Market research:**
- "What are the most traded esports markets today?"
- "Show me all open Bitcoin markets ending this week"
- "What's the implied probability of a Fed rate cut in January?"
- "Find markets about the Champions League winner"

**Price and data:**
- "What's the current price of cfb-uconn-flatl-2026-12-18-total-67pt5?"
- "Show me the NO order book for that market"
- "Is Real Madrid mispriced in the Champions League winner market?"

**Portfolio:**
- "What's my balance?"
- "Show me my open positions and P&L"
- "What's my current risk state and mandate?"
- "Which edges did earlier scans find?"

**Trading (requires approval):**
- "Buy 10 YES shares of <slug> at 42 cents"
- "Sell my NO position in <slug>"
- "Place the size analyze recommended"

**Web research:**
- "What's the latest news on the UConn vs Florida Atlantic game?"
- "Search for recent Bitcoin ETF developments"

---

## Tool Reference

The agent has access to the following tools (`src/pmbot/agent/tools.py`). You never call these directly — the agent selects them based on your query. Every tool input is validated before it runs.

### search_markets

With a query, events matching keywords (each with up to 8 open markets); without a query, the most-traded open markets.

| Parameter | Description |
|---|---|
| `query` | Keywords; empty for top markets |
| `limit` | Max results (1–50) |

### get_market

Details for one market (prices, spread, volume, liquidity, end date, resolution text, tick and minimum size), or with `include_event`, every open market in the parent event.

| Parameter | Description |
|---|---|
| `market` | Slug, polymarket.com URL, condition ID or numeric market ID |
| `include_event` | Return the whole outcome ladder |

### get_order_book

Top of the book (8 levels each side) for the YES or NO outcome.

| Parameter | Description |
|---|---|
| `market` | Market reference |
| `side` | `yes` or `no` |

### analyze_market

The same pipeline as `analyze`: research, edge, Kelly size and the six risk gates. Uses one research run from the daily budget unless cached. Never places an order.

| Parameter | Description |
|---|---|
| `market` | Market reference |
| `refresh` | Force fresh research instead of the cache |

### recent_edges

Edges already computed by earlier `analyze`/`scan` runs, plus recent alerts. Free — no research.

### portfolio

Balance, open positions, circuit breaker and mandate — the paper account in paper mode, otherwise the live wallet.

### review_positions

The same review as `review`, read-only and free: cached reports only, no research, no orders. The agent says what it is based on (the local ledger, stale reports, the book snapshot, how many shares the bids can absorb) and never treats a suggested sell as done.

### place_order

Places an order through the same chokepoint as `buy`/`sell` (mandate, kill switch, circuit breaker). A buy must also be backed by a still-valid research report, pass the six risk gates on fresh order books and stay within the adaptive-Kelly size — a larger order is refused, not reduced. **Always asks you to approve** (`Approve? [y/N]`); if you decline, the agent does not retry.

| Parameter | Description |
|---|---|
| `market` | Market reference |
| `side` | `yes` or `no` |
| `action` | `buy` or `sell` |
| `shares` | Number of shares |
| `limit_price` | 0.01–0.99, or `null` for a marketable order with a 2¢ slippage cap |

### web_search

With Claude: Anthropic's server-side web search (up to 5 searches per turn, no extra key). With other providers: Tavily search, available only if `TAVILY_API_KEY` is set.

### web_fetch

With Claude: Anthropic's server-side web fetch. With other providers: a local fetch that returns a page's readable text.

---

## Market References

Polymarket identifies markets by slug rather than by ticker. Anywhere a command takes `<ref>`, you can use:

| Form | Example | Description |
|---|---|---|
| Market slug | `cfb-uconn-flatl-2026-12-18-total-67pt5` | One yes/no market |
| Event slug | `bitcoin-above-on-december-18-2026` | A group of markets; resolves to its most liquid open market |
| URL | `https://polymarket.com/event/<event-slug>/<market-slug>` | Copied from the website (with or without `https://`) |
| Condition ID | `0x` + 64 hex characters | The on-chain market identifier |
| Market ID | `501234` | Numeric Gamma market ID |

**Price interpretation:** prices are probabilities between $0.01 and $0.99 (the CLI also accepts cents: `42` = $0.42 = 42%). Each market has a YES and a NO outcome; YES + NO prices sum to about $1. There is no shorting: betting against an outcome means buying NO. **Neg-risk** events are mutually exclusive outcomes (only one can resolve YES), so the risk gate allows one leg per event. Collateral is pUSD.

---

## Keyboard Shortcuts

| Key | Action |
|---|---|
| `Enter` | Submit message or command |
| `Ctrl+C` | Clear the current line; while a command or agent turn is running, interrupt it (stops `watch`) |
| `Ctrl+D` | Exit the app (or type `exit` / `quit`) |
| Up/Down arrows | Navigate input history (saved to `~/.polymarket-bot/history`) |

---

## Tips

- **Paper mode** (the default; `--live` or `PM_BOT_LIVE=true` for real money): trade with a $1000 paper bankroll while learning — fills walk the live order book (a large order pays the VWAP; what the book cannot fill within the limit or slippage is reported `partial`)
- **Check the gates, not just the edge**: a huge edge on a near-certain market is almost always a model error; the sanity gate blocks it, and evidence grade D means the estimate is mostly a prior
- **Watch for anchoring**: when a report quotes Kalshi, Polymarket or bookmaker odds, `analyze` warns of possible market-price anchoring (`*` in `scan`) and sizes at quarter-Kelly — treat that edge as weak. Merely naming a venue does not count
- **Review open positions**: `pmbot review --paper` is free; it tells you when the bids already pay more than the model thinks the position is worth
- **Live games move fast**: the model cannot see in-play scores, so research on a match already in progress is unreliable
- **Be specific**: "BTC markets ending this week" works better than "crypto"; copy slugs from the tables (they are never truncated)
- **Trade safely**: every order requires explicit confirmation, and the mandate caps (500 shares, $100 per order, $50 daily loss by default) apply to manual and agent orders alike
- **Let data accumulate**: run `pmbot settle` now and then so outcomes get recorded; `backtest --mode forecast` means little before about 30 resolved markets
- **Save research budget**: `scan --dry-run`, `edges` and `alerts` reuse stored results for free
