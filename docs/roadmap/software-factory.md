# Software factory

Status: approved 2026-12-27 (stages 0 to 4).

The goal is to take a change from a written spec to a pull request that is ready
to merge, with evidence, without touching real money. A person approves the spec
and merges. Out of scope: automatic merge, live trading, strategy changes.

## Stages

| Stage | Content | Done when |
|---|---|---|
| 0. Base | `scripts/check.py`; CI on the oldest supported Python; fix drift | CI is green, with a 3.11 job |
| 1. Rules a machine checks | Rule table in `AGENTS.md`, repository tests, a confirm hook, a protected-path warning | Each new rule fails on a violating example |
| 2. Real verification | A `verify-pmbot` skill and `scripts/verify_pmbot.py`, which drive the CLI with a throwaway `PM_BOT_HOME` | Every journey catches a planted bug (`tests/test_verify_pmbot.py`) |
| 3. Property tests | Hypothesis for fees, Kelly, book walking, P&L | Every property catches a planted bug (`tests/test_money_bugs.py`) |
| 4. Model checking | `spec/LiveOrder.tla`, a TLA+ model of the live order life cycle, and `scripts/check_model.py` | Removing "store the id before sending", or any other modelled safeguard, gives a counterexample |
| 5. Optional | Bombadil on the REPL; noodle in supervised mode | Only if stages 0 to 4 still let bugs through |

Each stage is its own pull request and needs approval before it starts.
The real safety boundary is that an agent's environment holds no private key.
