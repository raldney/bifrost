+++
id = "factory-2b"
title = "One phase_merged event from every merge path"
kind = "unit"
status = "active"
owner = "raldney"
area = "factory"
plan = "bifrost-software-factory"
lane = "core"
priority = 1
branch = "feat/factory-2b-phase-merged-event"
depends_on = ["factory-4e", "factory-5b"]
touches = [
  "bifrost/core.py",
  "bifrost/merge.py",
  "bifrost/overview.py",
  "bifrost/pr.py",
  "bifrost/state_mirror.py",
  "bifrost/tui/load.py",
  "tests/test_phase_merged.py",
  "tests/test_abandon.py",
  "tests/test_admin.py",
  "tests/test_core.py",
  "tests/test_merge_batch.py",
  "tests/test_native_merge.py",
  "tests/test_overview.py",
  "tests/test_overview_reads.py",
  "tests/test_pr.py",
  "tests/test_state.py",
  "tests/test_tui_critical.py",
  "tests/test_tui_load.py",
]
created_at = "2026-12-28"
updated_at = "2026-12-28"
+++

# Unit factory-2b: One phase_merged event from every merge path

Read `docs/plans/factory/_common.md` first, then F2 in `docs/plans/software-factory.md`.

## Goal
Every phase that becomes merged leaves exactly one event, with its origin and the date of the merge.

## What to build
1. `phase_merged` with `via`, from `merge`, batch, `pr`, `mark-merged`, `submit_review`, `seed` and `state_mirror.import_jsonl` (insert and update). `reconcile` uses the same function in factory-2c.
2. The event carries the date of the merge commit, or `mergedAt` from `gh`, or says it is unknown. It never uses the date of the reviewed head.
3. `list_pending` skips merged and dropped phases; `request_review` and `claim_review` refuse them.
4. Panel: `_KIND_TABS`, `KNOWN_KINDS` and `_PENDING_PHASE_COLUMNS` (`merged_sha`, `dropped_at`).

## Acceptance criteria
- [ ] One parametrized test covers every path and counts one event each.
- [ ] Running `seed` or `state import` twice adds no second event.
- [ ] A merge that fails to commit in the database leaves no event.
- [ ] An open review of a merged phase is not offered or claimable.
- [ ] The gates of `_common.md` pass, with their output in `request_review(tests=...)`.

## Skills
- Implementer: `tdd-guide`, `python-patterns`, `surgical-patch`.
- Reviewer: `code-reviewer`, `adversarial-reviewer`.
