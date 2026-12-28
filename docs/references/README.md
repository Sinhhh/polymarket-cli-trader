# External references

These files record what was learned from external repositories and why each
part was taken or left out. **A reference is a source of knowledge, not code to
copy.** It tells us what pmbot lacks, what it already has, and what pmbot should
implement itself.

Nothing here is a dependency. No repository is added to `pyproject.toml`
because it appears in this folder.

## Where things live

| Layer | Holds | Examples |
|---|---|---|
| Python (`src/pmbot/`) | Everything that runs, including every rule that protects money: risk limits, Kelly cap, exposure, accounting, fees, execution | `trading/orders.py`, `risk/` |
| Python, research prompts | Prompts the runtime sends to an LLM. They live in code so `history/versions.py` hashes them | `research/prompt.py` |
| `.claude/skills/pmbot/` | How to **operate** pmbot (commands, safety checklist, reading results) | `SKILL.md`, `references/` |
| `AGENTS.md`, `docs/architecture/` | How to **develop** pmbot (structure, invariants, conventions) | `AGENTS.md` |
| `docs/references/` | Audits of external sources (this folder) | the files below |
| `docs/roadmap/` | Planned work, scoped per version | `v0.5-execution-quality.md` |

A rule that protects money is never only Markdown. If an agent must obey it, it
is enforced in Python.

## Audited references

| Reference | Commit audited | License | Verdict | Phase |
|---|---|---|---|---|
| [Polymarket Agent Skills](polymarket-agent-skills.md) | `91ee44ae113e` | none found | Reading only. Written for the previous SDK | 0.5 (check against the SDK) |
| [Polymarket Paper Trader](polymarket-paper-trader.md) | `55bb35b79568` | MIT | Fee formula to check against; nothing to port | 0.5 |
| [Oracle3](oracle3.md) | `aab8fd71bed8` | Apache-2.0 + MIT (NOTICE) | Relation math worth learning; does not verify relations | 0.6 |
| [TradeMemory Protocol](tradememory-protocol.md) | `cb599bd36145` | MIT | Point-in-time recall idea only | 0.8 (implemented: `memory/recall.py`) |
| [TradingAgents](tradingagents.md) | `1d94c9c3a815` | Apache-2.0 | Role idea from the paper; the code is TypeScript for equities | 0.9 (planned: `docs/roadmap/v0.9-research-roles.md`) |
| [Alphapoly](alphapoly.md) | `47189cec22ee` | Apache-2.0 | The relation is an LLM's word; the simplest kind showed no pair below $1 | none before P3 is read |
| [Survey of Polymarket repositories](polymarket-repos-2026-12.md) | per repository | mixed | Four more read, none taken over | none |
| [Software factory repositories](software-factory.md) | per repository | mixed | Methods only; no code or text copied | factory stages 0 to 5 |

The first five were audited on 2026-12-21, the last two on 2026-12-27, from a shallow
clone of the default branch. Re-audit before relying on a later commit.

## Reviewing a new reference

Answer six questions in its file (template below):

1. **What to learn:** which idea or capability is worth learning?
2. **What to implement:** which part must become Python in pmbot?
3. **What to document:** which part belongs in `.claude/skills` (operating
   pmbot) or `AGENTS.md` (developing it)?
4. **What not to import:** what duplicates pmbot, is too complex, or adds risk?
5. **License and attribution:** may code or text be copied? Is a NOTICE kept?
   No license means no copying, only summarising in our own words.
6. **Already available?** Do pmbot or its pinned dependencies (above all
   `polymarket-client`) already do this? Prefer the dependency over a port.

Always record the upstream URL without tracking parameters, the full commit SHA
audited, the license, and what was selected. Never depend on an unpinned branch.

## Template

```markdown
# <Name>

- Upstream: <https://github.com/owner/repo>
- Commit audited: <full SHA> (<date>), version <x.y.z>
- License: <SPDX id, NOTICE requirements>
- Language / size: <...>

## What it actually is
## What pmbot already has
## Gaps it can help close
## 1. What to learn
## 2. What to implement (and where)
## 3. What to document
## 4. What not to import
## 5. License and attribution
## 6. Already available in pmbot or its dependencies?
## Acceptance (when the integration lands)
```
