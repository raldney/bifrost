+++
id = "factory-5b"
title = "Merge exactly what the owner confirmed"
kind = "unit"
status = "active"
owner = "raldney"
area = "factory"
plan = "bifrost-software-factory"
priority = 1
branch = "feat/factory-5b-merge-confirmation"
depends_on = ["factory-5a"]
touches = [
  "bifrost/cli.py",
  "bifrost/merge.py",
  "bifrost/tui/actions.py",
  "tests/test_merge_confirmation.py",
  "tests/test_cli.py",
  "tests/test_merge_batch.py",
  "tests/test_merge_result.py",
  "tests/test_native_merge.py",
  "tests/test_owner_confirm.py",
  "tests/test_tui_actions.py",
  "tests/test_tui_critical.py",
]
created_at = "2026-12-28"
updated_at = "2026-12-28"
+++

# Unit factory-5b: Merge exactly what the owner confirmed

Read `docs/plans/factory/_common.md` first, then F5 in `docs/plans/software-factory.md`.

## Goal
What reaches the base is the review and the head the owner saw, one answer per critical phase.

## What to build
1. The confirmation passes `(phase, review_id, head_sha)` to the merge, in the CLI and in the panel. Check it before `git merge` and right before `git push`.
2. One merge at a time per repository (file lock).
3. After a push that worked, always record the merge; if something moved meanwhile, add a `warning` field to the `review_decided` event. Do not create an event kind here: the panel maps every kind.
4. The queue skips critical phases and lists them; each needs `bifrost merge <phase> --user-ok`.
5. A local base with commits `origin` does not have is refused at the start.

## Acceptance criteria
- [ ] A new review or commit between the question and the merge stops it before the push.
- [ ] `--queue --user-ok` merges no critical phase.
- [ ] Two merges at the same time: the second is refused and changes nothing.
- [ ] No path merges without the owner's confirmation.
- [ ] The gates of `_common.md` pass, with their output in `request_review(tests=...)`.

## Skills
- Implementer: `tdd-guide`, `surgical-patch`, `senior-security`.
- Reviewer: `code-reviewer`, `adversarial-reviewer`, `senior-security`.
