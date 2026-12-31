+++
id = "factory-6"
title = "Flow numbers per plan in bifrost stats"
kind = "unit"
status = "active"
owner = "raldney"
area = "factory"
plan = "bifrost-software-factory"
priority = 3
branch = "feat/factory-6-flow-stats"
depends_on = ["factory-2b"]
touches = [
  "bifrost/cli.py",
  "bifrost/flow.py",
  "tests/test_flow.py",
  "tests/test_cli.py",
  "tests/test_contract_json.py",
]
created_at = "2026-12-28"
updated_at = "2026-12-28"
+++

# Unit factory-6: Flow numbers per plan in bifrost stats

Read `docs/plans/factory/_common.md` first, then F6 in `docs/plans/software-factory.md`.

## Goal
The owner sees where time goes: waiting for review, rework or waiting for the merge.

## What to build
1. New module `bifrost/flow.py` with `flow_stats`. It lives outside `core.py`, so it does not wait for the chain.
2. Per `phases.plan`: start to first review, rounds per phase, approval to merge, phases per week, and returns by size of the first review.
3. Old `reviews.stat` text is read tolerantly; what cannot be read, and phases without stage times, are counted apart.
4. `bifrost stats` prints both; `core.stats` does not change.

## Acceptance criteria
- [ ] Numbers are checked against a fixture worked out by hand in the test.
- [ ] A phase with no known merge date never enters an average.
- [ ] An empty plan gives no division by zero.
- [ ] The panel's agent table is unchanged.
- [ ] The gates of `_common.md` pass, with their output in `request_review(tests=...)`.

## Skills
- Implementer: `tdd-guide`, `python-patterns`, `statistical-analyst`.
- Reviewer: `code-reviewer`, `statistical-analyst`.
