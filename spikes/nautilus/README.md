# Nautilus data spike

Read-only, throwaway code. Rules, thresholds and safety limits are in
[`docs/roadmap/nautilus-data-spike.md`](../../docs/roadmap/nautilus-data-spike.md).
No key, order or LLM call; `src/pmbot` is not changed.

**Stage 2 was planned for after the review of the paper rehearsal (around
2027-01-01). On 2026-12-26 the user chose to start it on 2026-12-27, beside the
rehearsal.** If a rehearsal cycle turns slow or rate-limited in those hours,
suspect the spike first. Run it from a separate worktree, so that the checkout
cron uses stays on its branch.

| File | Runs in | Does |
|---|---|---|
| `select_markets.py` | pmbot venv | Picks and freezes the 20 markets |
| `run.py`, `fault_proxy.py` | pmbot venv | Starts the recorders with a clean environment and forces the faults |
| `record_nautilus.py` | venv A (Python 3.13) | Contender A |
| `record_sdk.py`, `book.py` | pmbot venv | Contender B |
| `record_rest.py` | pmbot venv | The reference: pmbot's own REST books and settlement |
| `check_nautilus.py`, `check_fees.py` | venv A, pmbot venv | 50/50 replay and fees |
| `compare.py` | any | The report |

## Setup

```bash
uv venv --python 3.13 ~/nautilus-spike/venv
```

```bash
uv pip install --python ~/nautilus-spike/venv/bin/python --require-hashes --only-binary :all: -r spikes/nautilus/requirements.txt
```

## Run

From the repository, with the pmbot venv active:

```bash
python spikes/nautilus/select_markets.py --out ~/nautilus-spike/run --ends-within-hours 72
```

```bash
python spikes/nautilus/run.py --out ~/nautilus-spike/run --python-a ~/nautilus-spike/venv/bin/python --python-b "$(which python)" --minutes 480 --plan "kill@1200,kill@2400,cut@3600,cut@5400,cut@7200,cut@9000,freeze@10800:180,freeze@12600:180"
```

The same `run.py` command in the same folder adds a session. Ctrl+C stops it;
nothing keeps running. Three sessions of this plan give 12 cuts, 6 freezes and 6
kills; 10, 5 and 5 are needed. The kills come first so that one process then
runs long enough to measure its memory.

```bash
python spikes/nautilus/compare.py ~/nautilus-spike/run
```

The fee and 50/50 checks need the same clean environment:

```bash
python spikes/nautilus/run.py --out ~/nautilus-spike/run --python-a ~/nautilus-spike/venv/bin/python --python-b "$(which python)" --checks
```

## Stage 1 result (2026-12-26, cloud, 50 minutes)

Wiring only: none of this counts towards the pass criteria.

| | Nautilus | SDK + `book.py` |
|---|---|---|
| Book for V1 and V2 without a credential | yes | yes |
| Samples equal to REST | 1480 of 1480 | 1476 of 1476 |
| Active samples equal to REST | 916 of 916 | 916 of 916 |
| Coverage | 100% | 99.73% |
| Recovered: cut, freeze, kill | 3 of 3, 2 of 2, 2 of 2 | 3 of 3, 2 of 2, 2 of 2 |
| Freeze noticed after | 30 s | 21 s and 30 s |
| Peak memory, CPU time | 148 MB, 118 s | 101 MB, 134 s |
| Fees equal to pmbot's | 20 of 20 markets | not applicable |
| 50/50 not reported as a winner | yes (replay of 4 real markets) | yes (unit test) |
| Lines written here | 126 | 194 |

The comparison was tested with damaged streams: 5 s late gave 65 mismatches and
17 persistent ones; frozen after 15 minutes gave 450 and 333.

Found on the way:

- **Nautilus can start with an old tick size.** One market went from 0.01 to
  0.001 and Nautilus was restarted 53 s later. It loaded the old tick, refused
  every update of that market and asked for a new snapshot about four times a
  second until the next restart, five minutes later. Its book was up to 1.7 s
  behind and differed from the SDK's 11% of the time. The 2 s tolerance hides
  this, so look for `Book sequence lost` in `nautilus.log`. Whether it heals
  without a restart is not known.
- The SDK does not tell its user that the socket closed. `record_sdk.py` reads a
  private attribute for that (one workaround).
- No market resolved during the recording, so row 6 has only been tried with
  replayed and already resolved markets.
- `compare.py` uses the tick of each sample, not the one in `markets.json`.
- A sample counts as comparable only if the stream had a valid book while the
  REST request ran. Otherwise it costs coverage.

## Tests

```bash
python -m pytest spikes/nautilus/tests -q
```
