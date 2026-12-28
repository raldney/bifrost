+++
id = "factory-0b"
title = "Port reviewer family, slot env, handover and stalled"
kind = "unit"
status = "active"
owner = "raldney"
area = "factory"
plan = "bifrost-software-factory"
lane = "core"
priority = 1
branch = "feat/factory-0b-family-env-handover"
depends_on = ["factory-0a"]
touches = [
  "bifrost/cli.py",
  "bifrost/config.py",
  "bifrost/core.py",
  "bifrost/init.py",
  "bifrost/server.py",
  "bifrost/state_mirror.py",
  "bifrost/tui/actions.py",
  "bifrost/tui/writes.py",
  "tests/test_family_env_handover.py",
  "tests/test_cli.py",
  "tests/test_config.py",
  "tests/test_contract_json.py",
  "tests/test_init.py",
  "tests/test_presence.py",
  "tests/test_server.py",
  "tests/test_state.py",
  "tests/test_tui_actions.py",
  "tests/test_tui_writes.py",
]
created_at = "2026-12-28"
updated_at = "2026-12-28"
+++

# Unit factory-0b: Port reviewer family, slot env, handover and stalled

Read `docs/plans/factory/_common.md` first, then F0 in `docs/plans/software-factory.md`.

## Goal
The queue knows who may review, isolates each running phase and says when one stopped moving.

## What to build
1. Port from `origin/feat/pdr3392/communityIdeas`: f4416f8, b42cb0f, 1b2a333 and f7a3b02 (`review_other_family`, `claimable_reviews`); e28dfb0 and 0f645b1 (`{slot}`, `{phase}`, `[phase_env]` in the checks); 4e671b7 (`stalled`); c99ef33 (handover).
2. `review_other_family` stays off by default. Its fail-closed version is factory-1b, not this unit.
3. `slot` belongs to this machine: leave it out of the state mirror, as `worktree` is.

## Acceptance criteria
- [ ] Two running phases never get the same `{slot}`, and a finished one frees it.
- [ ] `wait --reviews` does not wake an agent for a review it cannot claim.
- [ ] `start_phase` returns a handover only when the phase changes hands.
- [ ] A phase with no commit for `stalled_after_minutes` shows as stalled in `bifrost status`.
- [ ] The gates of `_common.md` pass, with their output in `request_review(tests=...)`.

## Skills
- Implementer: `tdd-guide`, `python-patterns`, `surgical-patch`.
- Reviewer: `code-reviewer`, `adversarial-reviewer`.
