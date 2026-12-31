+++
id = "factory-4d"
title = "Detect skipped tests and loosened checks in a diff"
kind = "unit"
status = "active"
owner = "raldney"
area = "factory"
plan = "bifrost-software-factory"
priority = 3
branch = "feat/factory-4d-evidence-scan"
depends_on = []
touches = [
  "bifrost/evidence.py",
  "tests/test_evidence.py",
]
created_at = "2026-12-28"
updated_at = "2026-12-28"
+++

# Unit factory-4d: Detect skipped tests and loosened checks in a diff

Read `docs/plans/factory/_common.md` first, then F4 in `docs/plans/software-factory.md`.

## Goal
Tell the reviewer when a change turns tests off or relaxes lint and types.

## What to build
1. New module `bifrost/evidence.py`: pure functions over the text of `git diff`. No git, no database.
2. Report added skip markers (pytest, unittest, Jest, Vitest, JUnit) and changes in lint, type and test settings, each with file and line.
3. It informs and refuses nothing. factory-4e stores the result with the review.

## Acceptance criteria
- [ ] A skip that already existed, or was removed, is not reported.
- [ ] A marker inside a string or a document is not reported, or the limit is written in the docstring.
- [ ] Renames, binary files and paths with spaces or accents do not break the reading.
- [ ] The gates of `_common.md` pass, with their output in `request_review(tests=...)`.

## Skills
- Implementer: `tdd-guide`, `python-patterns`, `lean-build`.
- Reviewer: `code-reviewer`, `adversarial-reviewer`.
