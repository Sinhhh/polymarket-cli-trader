from __future__ import annotations

from ..utils.fmt import c

# command → (usage, summary, details)
HELP: dict[str, tuple[str, str, str | None]] = {
    "search": (
        "search [query|event-slug|url] [--limit N] [--category X] [--min-liquidity N] [--closing-within D]",
        "Find events by keyword; an event slug/URL lists its markets; no query lists top markets by 24h volume.",
        None,
    ),
    "events": (
        "events [event-slug|url] [--tag slug] [--limit N]",
        "Top events, or one event's outcome ladder (multi-outcome markets).",
        None,
    ),
    "market": (
        "market <slug|url|condition-id> [--verbose]",
        "One market's detail card (prices, spread, liquidity, tick, min size).",
        None,
    ),
    "book": (
        "book <market> [--side yes|no] [--limit N]",
        "Order book depth for one outcome.",
        None,
    ),
    "history": (
        "history <market> [1h|6h|1d|1w|1m|max]",
        "YES price history as a sparkline.",
        None,
    ),
    "analyze": (
        "analyze <market> [--refresh] [--paper]",
        "Deep research → independent probability → edge vs. market → half-Kelly size → 5 risk gates. Offers to place the trade.",
        "Research is cached with a TTL that shrinks as the market nears its end date; --refresh forces a new run (counts against research.daily_limit). Refused (RESEARCH_BLOCKED) once the event has started, the scheduled end has passed or a result is proposed: web search may already show the outcome.",
    ),
    "scan": (
        "scan [--limit N] [--min-edge PP] [--min-liquidity USD] [--closing-within D] [--category X] [--dry-run]",
        "Research the most active markets and rank them by edge. --dry-run uses cached research only (free).",
        None,
    ),
    "arb-scan": (
        "arb-scan [event-slug|url|id] [--limit N] [--interval seconds]",
        "Research only: across the outcomes of neg-risk events, price the YES-on-all and NO-on-all baskets on real books, net of fees. Never places an order.",
        "Checks the top N events by 24h volume (default 50, max 200), or one event. Only a neg-risk event that is\n"
        "not augmented, with every outcome open and tradable, is structurally verified (exactly one outcome\n"
        "resolves YES); every other event is listed with the reason and not priced. Each leg's Gamma fee\n"
        "schedule is checked against the CLOB's; an unverified fee leaves the basket unsized.\n"
        "A basket holds the same shares of every outcome to resolution: YES on all pays 1, NO on all pays n−1.\n"
        "Recommendation: monitor (positive net edge on the current books) or reject. Each scan is recorded\n"
        "(history event ARB_SCAN) when history.enabled is on.\n"
        "--interval S repeats the scan every S seconds (at least 30) until Ctrl+C, for `arb-report`;\n"
        "with --json it streams one object per scan.",
    ),
    "arb-report": (
        "arb-report [--days N] [--limit N]",
        "How long recorded basket candidates lasted, from past arb-scans: episodes, lasted at least, gone within. Metrics only.",
        "Reads ARB_SCAN events from the last N days (default 7). An episode is a run of consecutive scans of\n"
        "one verified event in which a basket showed a positive net profit. The time between scans is the\n"
        "resolution: an episode seen once lasted somewhere between 0 and the next scan. Nothing is traded or\n"
        "simulated. --limit sets how many recent episodes are listed (default 20).",
    ),
    "edges": (
        "edges [--limit N] [--min-edge PP]",
        "Latest stored edge per market (no research, no cost).",
        None,
    ),
    "watch": (
        "watch <market> [--interval S]   |   watch --scan [--interval MIN] [--json]",
        "Live order-book ticker for one market, or a recurring edge scan. --json streams NDJSON.",
        None,
    ),
    "buy": (
        "buy <market> <shares> [price] [yes|no] [--paper|--live] [--slippage C] [--yes]",
        "Buy shares. With a price: limit order (0.42 or 42 = 42¢). Without: marketable order capped at touch + slippage (default 2¢).",
        None,
    ),
    "sell": (
        "sell <market> <shares> [price] [yes|no] [--paper|--live] [--slippage C] [--yes]",
        "Sell shares you hold.",
        None,
    ),
    "cancel": (
        "cancel <order-id> | cancel --all",
        "Cancel a resting order, or every open order (works with the kill switch on).",
        None,
    ),
    "orders": ("orders", "Open (resting) orders on the exchange.", None),
    "sync": (
        "sync",
        "Reconcile live orders, fills and wallet positions with the exchange.",
        None,
    ),
    "portfolio": (
        "portfolio [--paper] [--verbose]",
        "Balance, positions, P&L, drawdown, circuit breaker, mandate.",
        None,
    ),
    "review": (
        "review [--paper|--live|--shadow] [--refresh] [--record]",
        "Should each open position be held or exited? Compares the model's value for the side you hold with what the bids pay now.",
        "Actions, first match wins:\n"
        "  UNKNOWN            market data could not be fetched\n"
        "  SETTLE             resolved: run `pmbot settle`\n"
        "  WAIT RESOLUTION    closed, outcome not final\n"
        "  RESEARCH / REFRESH no report, or the report is stale\n"
        "  NO EXIT LIQUIDITY  no bids for the side you hold\n"
        "  EXIT               selling beats holding by more than review.exit_edge_buffer\n"
        "  REASSESS           holding is worth less than review.min_hold_edge more than selling\n"
        "  WATCH              within review.ending_soon_hours of the expected end\n"
        "  HOLD               otherwise (⚠ when the edge is gone at the low end of the range)\n"
        "Free by default (cached reports only); --refresh researches missing or stale reports.\n"
        "Selling is judged net of the taker fee (the Net column); with an unknown fee schedule\n"
        "the answer is at most REASSESS.\n"
        "Never places an order: EXIT/REASSESS print a suggested `pmbot sell` with an explicit\n"
        "--paper/--live and a slippage cap. Covers positions in pmbot's local ledger only.\n"
        "--record keeps one shadow observation per position (history for exit-policy\n"
        "backtests); it still never trades.\n"
        "--shadow reviews the shadow portfolio instead: one hypothetical position per market,\n"
        "opened from every analyze decision that passed the risk gates (shadow.enabled).\n"
        "It shows hold-to-resolution P&L for resolved ones and suggests no sells.\n"
        "Use `review --shadow --record` on a schedule to collect exit-study data.",
    ),
    "trades": ("trades [--paper|--live] [--limit N]", "Local trade ledger.", None),
    "settle": (
        "settle",
        "Sync resolutions: settle local/paper positions and label edge history with outcomes.",
        "Only results the exchange has verified are booked. A 50/50 split pays $0.50 a share once a\n"
        "second reading, at least 24 h after the first, agrees. Any other price waits.",
    ),
    "fee-check": (
        "fee-check [--limit N]",
        "Read-only: does each top market's Gamma fee schedule match the exchange's (CLOB)? Only matching markets can be bought by analyze or the agent.",
        "Checks the top N tradable markets by 24h volume (default 50, max 200) with the same check that\n"
        "runs before every AI BUY: Gamma fee schedule vs the CLOB market's fee parameters, read through\n"
        "the SDK. Statuses: match, mismatch, unknown on Gamma, no condition id, CLOB unavailable.\n"
        "Net Kelly sizes only 'match' markets; it never falls back to the gross edge. --json lists every market.",
    ),
    "approve": (
        "approve [--amount DOLLARS | --revoke]",
        "What the exchange's contracts may take from your wallet. Changes it only with --amount or --revoke.",
        "Live orders need it: pUSD for buys, outcome tokens for sells. An order never grants it by itself.\n"
        "--amount sets the pUSD allowance of each of the three contracts pmbot trades through, and allows\n"
        "selling. It replaces the old amount; buys use it up. There is no unlimited amount.\n"
        "--revoke takes everything away. Both are transactions, and ask you to type the amount (or\n"
        "`revoke`) in a terminal; --yes and --json are refused. It never creates a wallet.",
    ),
    "execution": (
        "execution [--paper|--live] [--days N] [--limit N]",
        "Execution quality: how orders filled against the book they were placed on (slippage vs mid, touch, the pre-trade estimate and the bound; fill rate; fees). Metrics only.",
        "Each order since schema v5 stores a pre-trade estimate from the book its caps were checked on.\n"
        "Costs are per share and share-weighted, + = worse for pmbot. Paper and live, and each order\n"
        "source (cli, analyze, agent), are reported apart; without --paper/--live both modes are shown.\n"
        "Paper fills are the estimate by construction (vs est. ≈ 0). Fills booked at the order's limit\n"
        "with no trade record are left out of the price metrics. Default window 30 days; --limit sets\n"
        "how many recent orders are listed (default 10).\n"
        "Paper fills checked on a later book: the runtime reads the book again 5s or more after each of\n"
        "its paper fills; the share still fillable within the order's bound, and the price difference.\n"
        "Paper vs live (live orders): the paper estimate on the same book vs the fills booked within 30s\n"
        "of the order (shares, VWAP, fee per share) and the shares `sync` booked later. Orders with an\n"
        "unknown outcome or no estimate are counted, not compared. No paper trade is created.",
    ),
    "calibration": (
        "calibration [--paper]",
        "Brier score and skill vs. the market from settled positions, by category, with reliability buckets.",
        None,
    ),
    "memory": (
        "memory [market] [--category X] [--as-of ISO|epoch] [--limit N]",
        "Point-in-time forecast memory: how pmbot's own resolved forecasts scored (Brier, skill vs. the market, bias) in a category, as of a time. Read-only.",
        "A forecast counts only if it was made AND pmbot had observed its outcome (settle) by --as-of\n"
        "(default now); nothing later is used or counted. A market argument uses its category and leaves the\n"
        "market itself out. One forecast per market (the last made before the close), valid pre-event\n"
        "forecasts only. Examples are ranked by recency (half-life 90 days). The memory feeds no research\n"
        "prompt, size or gate.",
    ),
    "run": (
        "run --paper [--interval MIN]   |   run --status",
        "The paper runtime: one cycle (settlements, review --record, scan), then exit. Places paper orders only with autonomy.paper on. Schedule it with cron or a systemd timer.",
        "Each cycle, in order: record resolved outcomes (settle), record review observations of\n"
        "paper and shadow positions (cache only), and run the edge scan (runtime.scan_limit markets,\n"
        "closing within runtime.closing_within_days), within research.daily_limit and the LLM-call\n"
        "and web-search caps; research.ab_fraction samples A/B pairs as in `scan`. A failed step is\n"
        "recorded and the next one still runs; the next cycle retries. A config problem blocks the\n"
        "cycle. One runtime at a time (an OS lock in the app home). With autonomy.paper on it also\n"
        "researches the markets it holds (autonomy.max_held_refreshes_per_day, on top of\n"
        "research.daily_limit) and opens and closes\n"
        "paper positions. It never places a live order and needs no wallet key. --interval MIN (≥15) loops in the process instead of exiting; the first\n"
        "Ctrl+C or SIGTERM stops after the step in progress. Exit codes: 0 ok, 1 a step failed,\n"
        "2 blocked (config), 3 another run holds the lock, 4 database error, 130/143 interrupted.\n"
        "--status shows the last runs, a missed run (no ok run within 2 × runtime.expected_interval_min)\n"
        "or a crashed one, research used today against the caps, the paper account's value, and\n"
        "positions that could not be reviewed.",
    ),
    "notify": (
        "notify [--test]",
        "Which alert channels of the runtime are set up (heartbeat, Telegram). --test sends one message on each.",
        "Set in .env: PM_BOT_HEARTBEAT_URL is called after every cycle that ran, for a service that alerts\n"
        "when the calls stop; PM_BOT_TELEGRAM_TOKEN and PM_BOT_TELEGRAM_CHAT get one message when a problem\n"
        "starts, one when it is over, and a daily summary in counts. runtime.alerts false mutes Telegram.\n"
        "Exit code 1 when --test could not deliver on every channel.",
    ),
    "backtest": (
        "backtest [--mode signals|forecast|kelly|exits|ab] [--days N] [--min-edge PP] [--min-price C] [--max-price C] [--category X] [--record] [--export file.csv]",
        "Score this bot's own records. signals (default): recorded edges, resolved vs. outcome, open ones marked to market apart. forecast: research reports as forecasts. kelly: sizing policies replayed on recorded decisions and books. exits: exit rules vs. holding, on recorded review observations. ab: research.mode roles vs. single on paired forecasts (research.ab_fraction).",
        "--mode ab scores the pairs research.ab_fraction sampled (both modes, same market, same time):\n"
        "paired Brier and log-loss differences roles − single with event-clustered CIs, first and\n"
        "second half, coverage and cost per forecast per mode, calibration per arm, breakdowns by\n"
        "category and resolution complexity. Only pairs under the current prompt and policy hashes\n"
        "are scored. It reports; it does not decide (roadmap v0.9 §9). Default lookback 180 days.\n"
        "--mode ab --record keeps this run as a fixed read, at most one per research.ab_read_every_days\n"
        "(30); only recorded reads count toward §9 (no peeking), any other run is an interim look.\n"
        "--mode forecast scores each research report once (Brier, log loss, model vs. the market price\n"
        "at forecast time, calibration, breakdowns, range diagnostics), skipping forecasts made after\n"
        "the market closed or its scheduled end. Default lookback 180 days (signals: 15).\n"
        "Forecast skill is not trading performance: no spreads, fees, sizing, fills or exits.\n"
        "--mode kelly replays every recorded analyze or runtime decision (pre-event, market gates passed,\n"
        "not grade D, with a recorded book) in time order, one paper.bankroll per policy:\n"
        "pmbot (recorded multiplier), full, half, quarter, range-low (unfavourable end of the\n"
        "range) and flat-2%. Each buys on the recorded asks and holds to resolution, net\n"
        "of the recorded taker fee (gross for decisions from before 0.11.3). Mandate loss limits, circuit breakers and exits are not modelled. Default lookback 180 days.\n"
        "--mode exits replays the observations `review --record` and `review --shadow --record`\n"
        "kept for each position, per source (shadow, paper, live, never pooled), and compares\n"
        "rules with holding to resolution: hold, pmbot (first EXIT), pmbot+reassess, edge<0,\n"
        "edge<-5pp and range-low<0. A rule sells the liquidatable shares at the recorded bid VWAP,\n"
        "net of the taker fee (gross for reviews from before 0.11.2), and holds the rest. Exits are as late as the review interval.",
    ),
    "alerts": (
        "alerts [--limit N]",
        "Edges above alerts.min_edge raised by scans.",
        "Raised on the gross edge; each alert also shows the edge after the estimated taker fee and a class:\n"
        "edge after fees (still >= alerts.min_edge), fees eat it, or fee unknown (no fee schedule).\n"
        "Alerts recorded before this was added are shown as not classified.",
    ),
    "mandate": (
        "mandate | kill [reason] | resume",
        "Hard order caps and the kill switch, enforced at the order chokepoint. "
        "The kill switch refuses every BUY; sells and cancels still work.",
        "`kill` is confirmed once no BUY can still commit. If it says not confirmed, the switch is on\n"
        "but one BUY that had already started may complete: run `kill` again to confirm.",
    ),
    "config": (
        "config [key] [value]",
        "List, read or change runtime settings (risk.*, mandate.*, research.*, model, ...).",
        "Every numeric setting has a valid range (SETTING_RANGES: fractions in (0, 1], counts as whole\n"
        "numbers, money and times positive) and related pairs must agree (min_market_prob < max_market_prob,\n"
        "kelly_multiplier_uncertain <= kelly_multiplier). An out-of-range value is refused; one found in\n"
        "config.json (a hand edit) refuses every BUY until it is fixed.\n"
        "A setting that affects trading waits up to 15 s for a BUY in progress, else nothing is written.\n"
        "research.mode is single (default) or roles: researcher + resolution analyst + adversarial reviewer;\n"
        "only the researcher gives the probability and, in this version, the roles change no size.\n"
        "research.ab_fraction (0 = off) samples research runs for a shadow run in the other mode,\n"
        "scored by `backtest --mode ab`; a shadow is never cached, sized or alerted on.\n"
        "research.max_llm_calls_per_day / research.max_web_searches_per_day refuse a run whose worst case\n"
        "would not fit what is left today; research.daily_limit counts markets, whatever the mode. A busy LLM\n"
        "provider (429, 503) is waited for, at most 5 minutes per scan; then no more markets are started.",
    ),
    "evidence": (
        "evidence [--read]",
        "Progress of the evidence epoch, and the one read of the approved plan (docs/roadmap/p3-evidence-plan.md).",
        "Without --read: events entered, days, and the possible read dates. Never a result.\n"
        "--read makes the read once it is due, on a copy of the database kept in ~/.polymarket-bot/evidence/,\n"
        "and records it. It is made once: a second --read shows the same result again. It needs the runtime\n"
        "to be idle. No network call, no LLM.",
    ),
    "chat": (
        "chat   (or run with no command)",
        "Conversational agent with market, research, portfolio and (approval-gated) trading tools.",
        None,
    ),
    "init": ("init", "Setup wizard: LLM key, Polymarket wallet, paper mode.", None),
}

GROUPS = [
    ("Discover", ["search", "events", "market", "book", "history"]),
    (
        "Research & edge",
        ["analyze", "scan", "arb-scan", "arb-report", "edges", "watch", "alerts"],
    ),
    (
        "Trade",
        [
            "buy",
            "sell",
            "cancel",
            "orders",
            "sync",
            "execution",
            "fee-check",
            "approve",
        ],
    ),
    ("Account & risk", ["portfolio", "review", "trades", "mandate", "config"]),
    (
        "Learn",
        ["settle", "calibration", "memory", "backtest", "run", "notify", "evidence"],
    ),
    ("Other", ["chat", "init"]),
]


def build_help(topic: str | None = None) -> str:
    if topic and topic in HELP:
        usage, summary, details = HELP[topic]
        return "\n".join(
            [c.bold(usage), "", summary, f"\n{details}" if details else ""]
        )
    lines = [
        c.bold("Polymarket Trading Bot CLI"),
        "",
        "Usage: pmbot <command> [args] [--json]",
        "",
    ]
    for group, cmds in GROUPS:
        lines.append(c.bold(group))
        lines += [f"  {cmd:<12} {HELP[cmd][1]}" for cmd in cmds]
        lines.append("")
    lines += [
        c.bold("Global flags"),
        "  --json        JSON envelope output for scripts and agents",
        "  --paper       use the paper ledger (the default); --live trades live (or set PM_BOT_LIVE=true)",
        "  --yes, -y     skip confirmation prompts",
        "  --model M     LLM for research and chat (default claude-sonnet-5-6)",
        "",
        f"Details: {c.cyan('pmbot help <command>')}",
    ]
    return "\n".join(lines)
