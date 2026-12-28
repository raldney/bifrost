+++
id = "factory-3b"
title = "The server enforces the phase, role and run token of a run"
kind = "unit"
status = "active"
owner = "raldney"
area = "factory"
plan = "bifrost-software-factory"
lane = "core"
priority = 2
branch = "feat/factory-3b-run-boundary"
depends_on = ["factory-1b", "factory-2d", "factory-4f"]
touches = [
  "bifrost/core.py",
  "bifrost/server.py",
  "tests/test_run_boundary.py",
  "tests/test_agent_slot.py",
  "tests/test_contract_mcp.py",
  "tests/test_core.py",
  "tests/test_presence.py",
  "tests/test_server.py",
]
created_at = "2026-12-28"
updated_at = "2026-12-28"
+++

# Unit factory-3b: The server enforces the phase, role and run token of a run

Read `docs/plans/factory/_common.md` first, then F3 in `docs/plans/software-factory.md`.

## Goal
An agent started by the runner cannot act outside the phase and role it was started for.

## What to build
1. With `BIFROST_ONLY_PHASE` and `BIFROST_ROLE` set, refuse `start_phase`, `request_review`, `claim_review`, `submit_review` and `ack` for another phase or role.
2. Store `BIFROST_RUN_TOKEN` on the `agents` row. It is not a secret for other agents to use: leave it out of `agents` output and of the log.
3. Only one of the two variables set, or an unknown role, refuses every mutating call.

## Acceptance criteria
- [ ] Each of the five tools has a test for the wrong phase and for the wrong role.
- [ ] `request_review` is checked against the phase of the branch, not against what the caller says.
- [ ] Without the variables, nothing changes for an ordinary session.
- [ ] The gates of `_common.md` pass, with their output in `request_review(tests=...)`.

## Skills
- Implementer: `tdd-guide`, `senior-security`, `mcp-server-builder`.
- Reviewer: `code-reviewer`, `adversarial-reviewer`, `senior-security`.
