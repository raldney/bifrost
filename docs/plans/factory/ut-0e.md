+++
id = "factory-0e"
title = "Show evidence and status notes in the phase detail"
kind = "unit"
status = "active"
owner = "raldney"
area = "factory"
plan = "bifrost-software-factory"
priority = 3
branch = "feat/factory-0e-tui-evidence"
depends_on = ["factory-0b"]
touches = [
  "bifrost/overview.py",
  "bifrost/tui/format.py",
  "tests/test_tui_evidence.py",
  "tests/test_overview.py",
  "tests/test_overview_reads.py",
  "tests/test_tui_format.py",
]
created_at = "2026-12-28"
updated_at = "2026-12-28"
+++

# Unit factory-0e: Show evidence and status notes in the phase detail

Read `docs/plans/factory/_common.md` first, then F0 in `docs/plans/software-factory.md`.

## Goal
The owner sees, in the panel, what the gate ran before approving a merge.

## What to build
1. Port a24fdf6 from `origin/feat/pdr3392/communityIdeas`: evidence lines and the `stalled` note. Leave out the notes about plans, requests and human review.
2. The panel opens the database read-only: without the new columns it shows nothing extra and does not fail.

## Acceptance criteria
- [ ] A review with evidence shows one line per command, with its exit code.
- [ ] A database written by `main` still opens in the panel.
- [ ] No text from the database is interpreted as Rich markup.
- [ ] The gates of `_common.md` pass, with their output in `request_review(tests=...)`.

## Skills
- Implementer: `tui-design`, `tdd-guide`.
- Reviewer: `code-reviewer`, `tui-design`.
