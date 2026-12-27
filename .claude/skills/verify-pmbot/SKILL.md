---
name: verify-pmbot
description: Prove that a change to this repository works by driving the real pmbot CLI as a user, offline and on paper, and keeping the transcript as evidence. Use after changing anything under src/pmbot, before opening a pull request, when asked to verify, reproduce or demonstrate pmbot behaviour, or when a bug report needs a reproduction. Not for trading or market research (use the pmbot skill).
---

# Verify pmbot

Passing tests show that functions work. This shows that the program does.
`scripts/verify_pmbot.py` runs the real CLI, one process per command, with a
throwaway home, no keys and no network. Only the exchange is fake: one market,
`will-it-rain`, whose prices you control.

Use `.venv/bin/python`; the project must be installed (`pip install -e '.[dev]'`).

## 1. Run the journeys the change can affect

```bash
.venv/bin/python scripts/verify_pmbot.py run paper_trade kill_switch --out /tmp/evidence
.venv/bin/python scripts/verify_pmbot.py run --out /tmp/evidence   # all of them
```

[references/features.md](references/features.md) says which journey covers which
part of pmbot, what is not covered, and what misleads. Read the row you need.

## 2. Drive the change itself

A journey that passes says nothing broke. It does not say the new behaviour is
there. Do what the user in the spec would do, in a home that you keep:

```bash
H=$(mktemp -d)
.venv/bin/python scripts/verify_pmbot.py cli --home $H -- buy will-it-rain 10 yes --paper --yes
.venv/bin/python scripts/verify_pmbot.py set --home $H 'bids=[[0.6,500]]' 'asks=[[0.62,500]]'
.venv/bin/python scripts/verify_pmbot.py cli --home $H -- portfolio --paper
.venv/bin/python scripts/verify_pmbot.py cli --home $H --answer n -- buy will-it-rain 10 yes --paper
.venv/bin/python scripts/verify_pmbot.py set --home $H 'resolved="yes"'
```

`--answer` runs the command in a real terminal and answers the `[y/N]` question.
Cover the success, a refusal, and whether the result is still there in the next command.

Work out expected numbers by hand before you look at the output.

For a bug, reproduce it first and keep that transcript. The fix is verified when the
same commands give the right result.

## 3. Report

Quote the commands and the lines of output that prove the point. Say what you did
not verify and why. Do not claim something works because a similar thing does.

## 4. Keep it true

New user-visible behaviour gets a check in a journey, in the same change. Then plant
a bug for it in `BUGS` in `tests/test_verify_pmbot.py`: a check that has never failed
has not been shown to check anything.

## Never

- Never use the real home (`~/.polymarket-bot`) or a `.env` with keys, and never add
  a key to a verification home, not even a made-up one.
- Never loosen an expected number to make a journey pass. Find out which side is wrong.
