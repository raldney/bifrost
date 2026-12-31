+++
id = "factory-0c"
title = "One stacking model: base_branch is always the root base"
kind = "unit"
status = "active"
owner = "raldney"
area = "factory"
plan = "bifrost-software-factory"
lane = "core"
priority = 1
branch = "feat/factory-0c-unified-stacking"
depends_on = ["factory-0b"]
touches = [
  "bifrost/cli.py",
  "bifrost/core.py",
  "bifrost/merge.py",
  "bifrost/plan.py",
  "bifrost/pr.py",
  "bifrost/server.py",
  "bifrost/specs.py",
  "bifrost/state_mirror.py",
  "bifrost/tui/actions.py",
  "tests/test_stacking.py",
  "tests/test_admin.py",
  "tests/test_contract_json.py",
  "tests/test_core.py",
  "tests/test_native_merge.py",
  "tests/test_plan.py",
  "tests/test_pr.py",
  "tests/test_server.py",
  "tests/test_specs.py",
  "tests/test_state.py",
  "tests/test_tui_actions.py",
]
created_at = "2026-12-28"
updated_at = "2026-12-28"
+++

# Unit factory-0c: One stacking model: base_branch is always the root base

Read `docs/plans/factory/_common.md` first, then F0 and decision 17 in `docs/plans/software-factory.md`.

## Goal
`phases.base_branch` never changes after the sync; `stacked_on` alone says what a phase is stacked on.

## What to build
1. Port `stack_on` from `origin/feat/pdr3392/communityIdeas` (e644b31, 45cee72, ba6c7ea, 2187581, c07a90e), storing the parent in the existing `stacked_on` column. Do not create a `stack_on` column in `phases`.
2. `start_phase` stops overwriting `base_branch`. It returns `"stacked_on"` (a string, as today) and `"stacked_branch"`.
3. `request_review` and `list_pending` diff against `compare_with`, resolved from `stacked_on`.
4. Migration: a legacy row whose `base_branch` is its parent's branch gets the root base back, following `stacked_on` with a `visited` set. A cycle or a missing parent leaves the row as it is and logs it.
5. `pr.open_pr`, the `pr open` preview and `BIFROST_BASE_BRANCH` of its hooks use the parent's branch while the parent is `PR_OPEN`: today they read the overwritten `base_branch`.
6. `pr sync` does not record a phase as merged when its PR was merged into the parent's branch; it lists it apart.

## Acceptance criteria
- [ ] A phase stacked on a `PR_OPEN` dependency and one with `stack_on` on an `APPROVED` parent both keep the root `base_branch` and start from the parent's branch.
- [ ] The PR of a stacked phase still opens against the parent's branch (`tests/test_pr.py`).
- [ ] A `main` database with `pr_url` and `stacked_on` migrates, twice in a row with the same result.
- [ ] A stack three phases deep and a cycle are both covered by tests.
- [ ] The gates of `_common.md` pass, with their output in `request_review(tests=...)`.

## Skills
- Implementer: `tdd-guide`, `database-designer`, `migration-architect`.
- Reviewer: `code-reviewer`, `adversarial-reviewer`, `database-designer`.
