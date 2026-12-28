+++
id = "factory-1a"
title = "Claims belong to the session that took them"
kind = "unit"
status = "active"
owner = "raldney"
area = "factory"
plan = "bifrost-software-factory"
lane = "core"
priority = 1
branch = "feat/factory-1a-session-claims"
depends_on = ["factory-0d"]
touches = [
  "bifrost/core.py",
  "bifrost/server.py",
  "bifrost/state_mirror.py",
  "tests/test_session_claims.py",
  "tests/test_agent_slot.py",
  "tests/test_contract_json.py",
  "tests/test_core.py",
  "tests/test_hardening.py",
  "tests/test_presence.py",
  "tests/test_reassign.py",
  "tests/test_server.py",
  "tests/test_state.py",
  "tests/test_contract_mcp.py",
  "tests/test_config_server.py",
]
created_at = "2026-12-28"
updated_at = "2026-12-28"
+++

# Unit factory-1a: Claims belong to the session that took them

Read `docs/plans/factory/_common.md` first, then F1 in `docs/plans/software-factory.md`.

## Goal
A dead session frees its phase at once, and a reused name never inherits another session's phase.

## What to build
1. Column `phases.claimed_session`, left out of the state mirror. The server passes its session id to the tools.
2. `agent_heartbeat`, `agent_touch` and `_renew` act by session, in one transaction, and never renew an expired claim.
3. Disconnect or dead process: the `IN_PROGRESS` claims of that session expire at once. `ready_work` and `start_phase` look for dead processes first. Compare the start time in `/proc/<pid>/stat` when it exists, to catch a reused PID.
4. Silent live process: its session closes after 90 s and its lease keeps running. When it wakes, follow "A live process that wakes up" in F1.
5. `request_review` accepts the caller's session, an empty `claimed_session`, or (only in `CHANGES_REQUESTED`) an ended one nobody replaced. It checks claim, state and head again in the write transaction.
6. `start_phase` rolls back and stores the worktree guarded by `claimed_session`. `reassign` clears it.

## Acceptance criteria
- [ ] Red tests (a), (b), (c), (d), (f), (h) and (i) of F1 exist and fail before the change.
- [ ] Killing an agent frees its phase at the next `ready_work`.
- [ ] A second session that reuses the name of a silent live one is refused `request_review` on its `IN_PROGRESS` phase.
- [ ] A session in progress for more than 30 minutes keeps its phase.
- [ ] The gates of `_common.md` pass, with their output in `request_review(tests=...)`.

## Skills
- Implementer: `tdd-guide`, `senior-backend`, `systematic-debugging`.
- Reviewer: `code-reviewer`, `adversarial-reviewer`, `senior-security`.
