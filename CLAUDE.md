# CLAUDE.md

## Workflow

- Commit and push after each change, on a branch of its own. Ask before you open a PR,
  push to `master`, tag or publish.
- Before opening a PR, ask whether it should bump the `pyproject.toml` version (patch, minor or
  major). There is no release workflow in this repo yet — the version only shows up in
  `pmbot --version` and in the installed package metadata.
- Run `.venv/bin/python scripts/check.py` before pushing (ruff, mypy, pytest and a CLI
  smoke test, the same command CI runs). Repository guidelines and invariants are in `AGENTS.md`.
- When a command's flags or signature changes, update ALL of these:
  - `src/pmbot/cli/parse_args.py` — `COMMANDS`/`ALIASES`, `VALUE_FLAGS`/`BOOL_FLAGS` and the `ParsedArgs` dataclass
  - `src/pmbot/cli/help.py` — `HELP` topic (usage + summary) and the `GROUPS` overview
  - `src/pmbot/cli/dispatch.py` — `run_command()` dispatch block
  - `src/pmbot/commands/<module>.py` — the handler that reads the flag
  - `src/pmbot/agent/tools.py` — the agent tool's JSON Schema and pydantic model, if the agent exposes it
  - `README.md` — commands table, flags table, and examples
  - `tests/test_parsing.py` — parser tests for the new flag
