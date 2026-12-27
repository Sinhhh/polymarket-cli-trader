# Software factory repositories

Ten repositories read on 2026-12-27 for `docs/roadmap/software-factory.md`, from
shallow clones of the default branch: the README and key files, not the whole code.
Nothing was copied and nothing became a dependency.

| Upstream | Commit audited | License | What to learn | Decision |
|---|---|---|---|---|
| <https://github.com/cursor/plugins> (`pstack/`) | `3f7f415a493a0d5d42c8a178469f0146e8e7f6a1` | MIT | Turn repeated mistakes into checks; reviewers keep only reproduced findings; verification skills | Rule table in `AGENTS.md` (stage 1) |
| <https://github.com/poteto/how> | `b1ef42969ea7a2bb50aa26c2480274828a0385e7` | MIT | Explain a subsystem before changing it | Idea only |
| <https://github.com/poteto/noodle> | `82d2921c52370f23f29086de81ccfb600939c037` | MIT | State in files, one worktree per agent, supervised merges | Not used now (stage 5) |
| <https://github.com/poteto/brainmaxxing> | `ec4d8e43dee639d6f5d94aed3ca16af7b298ecfc` | MIT | Record lessons after a session | No `brain/` folder; `AGENTS.md` already holds this |
| <https://github.com/facebook/react> (`compiler/`) | `599f5cd016e136d27f191af4312be13d20284397` | MIT | Input and expected-output fixtures; invariant assertions between passes | Test pattern to follow |
| <https://github.com/poteto/verification-skill-example> | `d5abe70d0d8c671672b6cef4069363f26c488feb` | none found | One file per feature: how to reach it, drive it, what misleads | Structure only (stage 2) |
| <https://github.com/microsoft/playwright> | `854ed017757ddb4c8f064fbc8360e1f6e2c8921e` | Apache-2.0 | Keep traces as evidence | Not installed: pmbot has no web UI |
| <https://github.com/antithesishq/bombadil> | `7e3056c32f31b85a186230ad52d779778df79b29` | MIT | Property-based exploration of terminal UIs | Later (stage 5) |
| <https://github.com/tlaplus/tlaplus> | `52a6ba2d8259ab43c365cc525d4f36e4da2986c9` | MIT | Model checking of ordering, crashes and concurrency | Stage 4, live order life cycle |
| <https://github.com/leanprover/lean4> | `ba40183e5ad35439ab699f42b4c3842c95080985` | Apache-2.0 | Proofs | Not used: a proof would cover a model, not the Python |

**Already available in pmbot?** pytest, mypy, ruff, AST import tests and a CI matrix
were already there. Missing were one shared check command, a list of which rule is
enforced where, and a scripted way to drive the real CLI.
