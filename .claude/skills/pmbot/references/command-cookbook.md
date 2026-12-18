# pmbot Command Cookbook

Run from the repository as `.venv/bin/pmbot`, or as `pmbot` when installed with pipx. Every command accepts `--json` and then prints one envelope: `{"ok": true, "command", "data", "timestamp"}` or `{"ok": false, "error": {"code", "message"}}`, with exit code 1 on error. Error codes: `INVALID_ARGS`, `NOT_FOUND`, `ORDER_REJECTED`, `NOT_CONFIGURED`, `BUDGET_EXCEEDED`, `ERROR`.

Legend: 🟢 read-only · 💲 spends research budget · 🟡 changes local state · 🔴 changes the live exchange.

## Discovery 🟢

```
pmbot search                                         # top markets by 24h volume
pmbot search "query" --limit 20 [--category Politics]
pmbot search <event-slug|url>                        # one event's markets
pmbot search --closing-within 7 --min-liquidity 10000 --limit 20
pmbot events [--tag esports] [--limit 10]
pmbot events <event-slug|url>                        # outcome ladder
pmbot market <ref> [--verbose]
pmbot book <ref> [--side yes|no] [--limit 5]
pmbot history <ref> [1h|6h|1d|1w|1m|max]
```

A copied slug ending in `…`, or a unique prefix of 8+ characters, resolves; an ambiguous prefix lists the candidates.

## Research 💲

```
pmbot analyze <ref> [--refresh] [--paper] [--model <id>]
pmbot scan [--limit 15] [--min-edge 5] [--min-liquidity 10000] [--closing-within 7] [--category X]
pmbot watch --scan [--interval 30]                   # recurring scan, minutes; runs until stopped
```

Free variants 🟢:

```
pmbot scan --dry-run                                 # cached research only
pmbot watch --scan --dry-run
pmbot edges [--min-edge 5] [--limit 20]
pmbot alerts
```

## Monitoring 🟢

```
pmbot watch <ref> [--interval 10] [--side no]        # seconds; runs until stopped
pmbot portfolio [--paper] [--verbose]                # aliases: status, positions
pmbot orders                                         # live resting orders
pmbot trades [--paper] [--limit 20]
pmbot mandate
```

## Learning Loop 🟡

```
pmbot settle
pmbot calibration [--paper]
pmbot backtest [--days 15] [--min-edge 0.5] [--min-price 5] [--max-price 95] [--category X] [--export results.csv]
```

## Trading

```
pmbot buy  <ref> <shares> [price] [yes|no] [--side yes|no] [--price p] [--slippage c] --paper --yes   # 🟡 paper
pmbot sell <ref> <shares> [price] [yes|no] --paper --yes                                                # 🟡 paper
pmbot buy  <ref> <shares> <price> <yes|no> --live --yes                                                 # 🔴 live
pmbot cancel <order_id>                                                                                  # 🔴 live, no prompt
```

Without `--yes`, pmbot refuses to place an order when it is not running in an interactive terminal.

## Controls 🟡

```
pmbot kill "reason"                                  # refuse all new orders
pmbot resume
pmbot config                                         # list settings
pmbot config <key>                                   # read one
pmbot config <key> <value>                           # change one — only on explicit request
```

Key settings: `risk.kelly_multiplier` (0.5), `risk.min_edge_threshold` (0.05), `risk.max_edge` (0.3), `risk.max_spread` (0.05), `risk.max_positions` (10), `risk.max_per_category` (3), `mandate.max_shares_per_order` (500), `mandate.max_notional_per_order` (100), `mandate.max_daily_loss` (50), `research.daily_limit` (50), `research.max_price_move` (0.05), `paper.bankroll` (1000).

## Useful jq Extracts (needs `jq` installed)

```
pmbot search "query" --json | jq -r '.data[] | [.slug, .title] | @tsv'
pmbot analyze <ref> --paper --json | jq '.data | {model: .edge.model_prob, market: .edge.market_prob, edge: .edge.edge, grade: .report.evidence_grade, passed: .risk_gate.passed, kelly}'
pmbot analyze <ref> --paper --json | jq '.data.risk_gate.checks[] | select(.passed == false)'
pmbot analyze <ref> --paper --json | jq '.data | {warnings, market_odds_mentions, refresh: .report.refresh_reason, stale: .report.stale_reason}'
```
