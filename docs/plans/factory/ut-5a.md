+++
id = "factory-5a"
title = "Test what will be pushed, not the phase alone"
kind = "unit"
status = "active"
owner = "raldney"
area = "factory"
plan = "bifrost-software-factory"
priority = 1
branch = "feat/factory-5a-merge-tested-result"
depends_on = ["factory-0d", "factory-4b", "factory-4c"]
touches = [
  "bifrost/merge.py",
  "tests/test_merge_result.py",
  "tests/test_merge_batch.py",
  "tests/test_native_merge.py",
]
created_at = "2026-12-28"
updated_at = "2026-12-28"
+++

# Unit factory-5a: Test what will be pushed, not the phase alone

Read `docs/plans/factory/_common.md` first, then F5 in `docs/plans/software-factory.md`.

## Goal
Every push carries a result that passed the checks.

## What to build
1. A refused push resets to the new `origin/<base>`, merges again and runs the checks again, with a limit of attempts. After the last one the checkout is back at `origin/<base>`.
2. `--batch` without `[merge].checks` is refused, naming the setting. A single-phase merge without them still works.
3. A single-phase merge runs the checks on the merged result, in the integration checkout.
4. `checks` and `after` come from `policy.py`; commands run with `procs.py`. A check that could not run is `MERGE_CHECK_ERROR` and returns no phase.
5. Keep `_back_to`: an edit made in the checkout while the merge runs is never thrown away.

## Acceptance criteria
- [ ] One red test per gap, written and seen failing before the fix.
- [ ] A conflict or failure that shows up only after the refused push leaves no unpushed merge commit.
- [ ] The base alone is checked before any phase is blamed.
- [ ] The gates of `_common.md` pass, with their output in `request_review(tests=...)`.

## Skills
- Implementer: `tdd-guide`, `systematic-debugging`, `git-worktree-manager`.
- Reviewer: `code-reviewer`, `adversarial-reviewer`.
