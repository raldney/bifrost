+++
id = "factory-0d"
title = "Port merge --queue and --batch, conflict return and blocking"
kind = "unit"
status = "active"
owner = "raldney"
area = "factory"
plan = "bifrost-software-factory"
lane = "core"
priority = 1
branch = "feat/factory-0d-merge-queue-batch"
depends_on = ["factory-0c"]
touches = [
  "bifrost/cli.py",
  "bifrost/core.py",
  "bifrost/merge.py",
  "tests/test_merge_batch.py",
  "tests/test_cli.py",
  "tests/test_contract_json.py",
  "tests/test_core.py",
  "tests/test_native_merge.py",
  "tests/test_tui_critical.py",
]
created_at = "2026-12-28"
updated_at = "2026-12-28"
+++

# Unit factory-0d: Port merge --queue and --batch, conflict return and blocking

Read `docs/plans/factory/_common.md` first, then F0 in `docs/plans/software-factory.md`.

## Goal
The owner merges every approved phase after one answer, with the combined result tested.

## What to build
1. Port from `origin/feat/pdr3392/communityIdeas`: 52cab03, c360870, f9e26db, e4843fc, 55211ac, f8cdaf0, ae8ad45, 08081c4, 12cbdb7, cb55f6a, df0982e and 80aa5a7 (`core.blocking`).
2. Adapt `_without` and the parent check of `prepare` to the single `stacked_on` of factory-0c.
3. Do not fix the gaps listed in F5 here: they belong to factory-5a and factory-5b.

## Acceptance criteria
- [ ] Two phases that pass alone and break together: the second goes back to its author and the first is merged.
- [ ] An interrupted batch leaves the integration checkout at its starting commit.
- [ ] A tracked file edited while the batch runs is never reset away.
- [ ] `bifrost stats` shows what holds the queue, and `core.stats` keeps its shape.
- [ ] The gates of `_common.md` pass, with their output in `request_review(tests=...)`.

## Skills
- Implementer: `tdd-guide`, `surgical-patch`, `git-worktree-manager`.
- Reviewer: `code-reviewer`, `adversarial-reviewer`.
