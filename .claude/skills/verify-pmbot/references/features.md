# What the journeys cover

| Journey | A user can | Changes that need it |
|---|---|---|
| `discovery` | search, open a market, read its book, get a clear error for an unknown one | `polymarket/public.py`, `normalize.py`, `commands/discovery.py`, `cli/json_out.py` |
| `paper_trade` | buy through several price levels within the slippage cap, see cash, position and trade, sell part | `trading/`, `risk/exposure.py`, `db/`, `commands/trade.py`, `commands/portfolio.py` |
| `refusals` | be refused: no `--yes`, too small, off tick, over the cap, live without a key | `trading/orders.py`, `risk/mandate.py`, `cli/dispatch.py`, `utils/env.py` |
| `kill_switch` | stop buying across processes, still sell, resume | `risk/mandate.py`, `utils/locks.py`, `cli/dispatch.py` |
| `settings` | change a cap that binds the next command; a bad value is refused | `utils/bot_config.py`, `commands/misc.py` |
| `settlement` | get paid once when the market resolves | `eval/settle.py`, `trading/ledger.py` |
| `confirmation` | decline or accept an order in a terminal | `cli/prompt.py`, `cli/dispatch.py` |
| `repl` | use the interactive prompt, and go on after an error | `cli/repl.py`, `cli/parse_args.py` |

## Not covered

- Live orders, `sync`, `cancel` and `orders` on the exchange. No key is ever used
  here; `tests/test_live_safety.py` and `tests/test_reconcile.py` cover the code.
- `analyze`, `scan`, `chat` and `run`: they need an LLM.
- `init` (the setup wizard), `watch`, `notify`, `arb-scan`, `fee-check`, `approve`, `history`.
- The real shape of Polymarket's answers. The offline exchange is written by hand, so
  a change of the SDK or the API passes here and fails for a user.

Say so in the report when a change touches one of these.

## What misleads

- **A `.env` in the current directory wins over the home.** The driver runs in the
  throwaway home for that reason. Running `pmbot` by hand in the repository does not.
- **A market order often fills in part.** Its cap is the best price plus 2 cents, and
  paper orders never rest. Exit code 0 does not mean that all shares were bought.
- **The number of shares asked for and the shares filled are two fields**
  (`requested_shares`, `shares`).
- **The average price is rounded to 4 decimals**, so cash can differ from an exact
  sum by a fraction of a cent on a large order.
- **`$100` an order is the default cap**, on shares × the slippage bound, not on the
  price paid.
- **Holdings are valued at the bid.** A position shows a loss right after the buy.
- **Without a terminal, `[y/N]` never appears**: the order is refused. Use `--answer`.
