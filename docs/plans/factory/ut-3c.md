+++
id = "factory-3c"
title = "What the runner would start next, and why not the rest"
kind = "unit"
status = "active"
owner = "raldney"
area = "factory"
plan = "bifrost-software-factory"
priority = 2
branch = "feat/factory-3c-run-queue"
depends_on = ["factory-1b", "factory-2d", "factory-4f"]
touches = [
  "bifrost/factory_queue.py",
  "tests/test_factory_queue.py",
]
created_at = "2026-12-28"
updated_at = "2026-12-28"
+++

# Unit factory-3c: What the runner would start next, and why not the rest

Read `docs/plans/factory/_common.md` first, then F3 in `docs/plans/software-factory.md`.

## Goal
A read-only function that turns the database into an ordered list of runs and a list of skipped phases with reasons.

## What to build
1. New module `bifrost/factory_queue.py`. Order: pending reviews, `CHANGES_REQUESTED`, `ABANDONED` owned by the runner, `OPEN`.
2. Take over only phases claimed by `factory-*` ids. List and skip the rest, `BLOCKED`, `PR_OPEN` and phases at the return limit.
3. Parked phases come in as an argument (a set of ids) and are skipped with their reason. Storing them is factory-3d.
4. Fill the placeholders for each role as F3 "Command placeholders" says, and build the ids `factory-<phase>-impl` and `factory-<phase>-rev`.

## Acceptance criteria
- [ ] The same database always gives the same order.
- [ ] A phase held by a person's session is listed with its reason and never returned as a run.
- [ ] Reading renews no claim and writes nothing.
- [ ] The reviewer of a phase is never its implementer id.
- [ ] The gates of `_common.md` pass, with their output in `request_review(tests=...)`.

## Skills
- Implementer: `tdd-guide`, `python-patterns`, `lean-build`.
- Reviewer: `code-reviewer`, `adversarial-reviewer`.
