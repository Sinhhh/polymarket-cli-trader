# Nautilus data spike

Read-only, throwaway code. Rules, thresholds and safety limits are in
[`docs/roadmap/nautilus-data-spike.md`](../../docs/roadmap/nautilus-data-spike.md).
No key, order or LLM call; `src/pmbot` is not changed.

**Stage 2 waits for the review of the paper rehearsal (around 2027-01-01).**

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
python spikes/nautilus/run.py --out ~/nautilus-spike/run --python-a ~/nautilus-spike/venv/bin/python --python-b "$(which python)" --minutes 480 --plan "cut@3600,freeze@5400:180,kill@7200"
```

The same `run.py` command in the same folder adds a session. Ctrl+C stops it;
nothing keeps running. Across the sessions the plan must reach 10 cuts, 5
freezes and 5 kills.

```bash
python spikes/nautilus/compare.py ~/nautilus-spike/run
```

The fee and 50/50 checks need the same clean environment:

```bash
python spikes/nautilus/run.py --out ~/nautilus-spike/run --python-a ~/nautilus-spike/venv/bin/python --python-b "$(which python)" --checks
```

## Tests

```bash
python -m pytest spikes/nautilus/tests -q
```
