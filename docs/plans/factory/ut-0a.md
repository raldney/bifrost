+++
id = "factory-0a"
title = "Port the review gate: verify, unit checks, evidence, size limits"
kind = "unit"
status = "active"
owner = "raldney"
area = "factory"
plan = "bifrost-software-factory"
lane = "core"
priority = 1
branch = "feat/factory-0a-review-evidence"
depends_on = []
touches = [
  "bifrost/config.py",
  "bifrost/core.py",
  "bifrost/init.py",
  "bifrost/plan.py",
  "bifrost/server.py",
  "bifrost/specs.py",
  "tests/test_gate_evidence.py",
  "tests/test_config.py",
  "tests/test_contract_json.py",
  "tests/test_core.py",
  "tests/test_init.py",
  "tests/test_plan.py",
  "tests/test_review_single_and_gate.py",
  "tests/test_server.py",
  "tests/test_specs.py",
]
created_at = "2026-12-28"
updated_at = "2026-12-28"
+++

# Unit factory-0a: Port the review gate: verify, unit checks, evidence, size limits

Read `docs/plans/factory/_common.md` first, then F0 and decision 16 in `docs/plans/software-factory.md`.

## Goal
A review carries proof of what ran, stored by bifrost and not typed by the author.

## What to build
1. Port from `origin/feat/pdr3392/communityIdeas` the slices of 4349c59, 023fe0a, 74e1816, the `checks` part of de4b793 and aaf7464, and the old-database reading of d27cb63. Read the final state of the branch too: later commits fix earlier ones.
2. `[review_gate].verify` and the unit field `checks`: commands without `{files}`; exit code, duration and output tail stored in `reviews.evidence`.
3. `max_changed_files` and `max_changed_lines` (0 = off), and removed tests listed in the evidence (a moved test is not a removed one).
4. Leave out everything decision 16 defers: `plan_review`, `review = "human"`, `shared_paths`, `returned_expiry_minutes`.

## Acceptance criteria
- [ ] A failing `verify` or `checks` command refuses the review; a passing one leaves its evidence in `list_pending`.
- [ ] A unit whose `checks` is a string, not a list, is refused with a named error.
- [ ] Size limits are off by default and refuse above the limit when set.
- [ ] A database created by `main` opens and keeps its phases and reviews.
- [ ] The gates of `_common.md` pass, with their output in `request_review(tests=...)`.

## Skills
- Implementer: `tdd-guide`, `python-patterns`, `surgical-patch`.
- Reviewer: `code-reviewer`, `adversarial-reviewer`.
