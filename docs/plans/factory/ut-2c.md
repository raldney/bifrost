+++
id = "factory-2c"
title = "Reconcile engine: classify, then record what git proves"
kind = "unit"
status = "active"
owner = "raldney"
area = "factory"
plan = "bifrost-software-factory"
priority = 1
branch = "feat/factory-2c-reconcile-engine"
depends_on = ["factory-2a", "factory-2b"]
touches = [
  "bifrost/reconcile.py",
  "tests/test_reconcile.py",
]
created_at = "2026-12-28"
updated_at = "2026-12-28"
+++

# Unit factory-2c: Reconcile engine: classify, then record what git proves

Read `docs/plans/factory/_common.md` first, then F2 in `docs/plans/software-factory.md`.

## Goal
Turn the git proof into a report and, when asked, into merged phases.

## What to build
1. New module `bifrost/reconcile.py`: a report that writes nothing, and an apply step that records only the phases the owner confirmed.
2. `IN_PROGRESS` is refused when the claiming session is alive or the branch has commits outside the base.
3. Apply checks each phase again inside the transaction, closes its open reviews and emits `phase_merged` with `via = "reconcile"`.

## Acceptance criteria
- [ ] On a fixture shaped like `extrator-calculos` (merged in git, `OPEN` in the database), every phase is reported and, after apply, `ready_work` offers none.
- [ ] The report leaves the database byte for byte the same.
- [ ] A phase started between the report and the apply is not recorded.
- [ ] Running apply twice changes nothing the second time.
- [ ] The gates of `_common.md` pass, with their output in `request_review(tests=...)`.

## Skills
- Implementer: `tdd-guide`, `database-designer`, `lean-build`.
- Reviewer: `code-reviewer`, `adversarial-reviewer`.
