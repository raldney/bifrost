+++
id = "factory-2a"
title = "Git proof that a phase is already on its base"
kind = "unit"
status = "active"
owner = "raldney"
area = "factory"
plan = "bifrost-software-factory"
priority = 2
branch = "feat/factory-2a-git-proof"
depends_on = []
touches = [
  "bifrost/gitproof.py",
  "tests/test_gitproof.py",
]
created_at = "2026-12-28"
updated_at = "2026-12-28"
+++

# Unit factory-2a: Git proof that a phase is already on its base

Read `docs/plans/factory/_common.md` first, then F2 in `docs/plans/software-factory.md`.

## Goal
A pure git reader that says whether, and by which commit, a branch was merged into a base.

## What to build
1. New module `bifrost/gitproof.py`. Input: repository, base ref, branch, base name and the approved head (or none). Output: proven (merge SHA, date, which proof) or not proven (reason).
2. Proof 1: the second parent of a merge commit reachable from the base is the approved head. Proof 2: the subject ends with exactly ` (<branch> -> <base>)`.
3. Not proven: more than one match by subject, or a commit on the base whose full body has `This reverts commit <40-char sha>` for that merge.
4. Read the history once for many phases: `extrator-calculos` has hundreds. No database access and no writes.

## Acceptance criteria
- [ ] `feat/aud-1` does not match a merge of `feat/aud-10`.
- [ ] A merge outside the first-parent line is found (decision 15).
- [ ] A branch just created, with no work, is not proven.
- [ ] A reverted merge, a squash and a duplicated subject are each reported with their reason.
- [ ] Branch names and subjects never reach a shell or a git option (a branch starting with `-`).
- [ ] The gates of `_common.md` pass, with their output in `request_review(tests=...)`.

## Skills
- Implementer: `tdd-guide`, `python-patterns`, `lean-build`.
- Reviewer: `code-reviewer`, `adversarial-reviewer`.
