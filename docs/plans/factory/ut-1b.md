+++
id = "factory-1b"
title = "Reviewer identity: any round, explicit family, reassigned inbox"
kind = "unit"
status = "active"
owner = "raldney"
area = "factory"
plan = "bifrost-software-factory"
lane = "core"
priority = 1
branch = "feat/factory-1b-reviewer-identity"
depends_on = ["factory-1a"]
touches = [
  "bifrost/core.py",
  "bifrost/server.py",
  "tests/test_reviewer_identity.py",
  "tests/test_contract_json.py",
  "tests/test_core.py",
  "tests/test_reassign.py",
  "tests/test_server.py",
  "tests/test_tui_writes.py",
]
created_at = "2026-12-28"
updated_at = "2026-12-28"
+++

# Unit factory-1b: Reviewer identity: any round, explicit family, reassigned inbox

Read `docs/plans/factory/_common.md` first, then F1 in `docs/plans/software-factory.md`.

## Goal
Nobody reviews a phase they worked on, and a phase that changes hands takes its verdicts along.

## What to build
1. `inbox` and `ack` follow the phase's current `claimed_by`; `_write_request` marks earlier verdicts read by `phase_id` alone.
2. `claim_review` refuses who implemented any round of the phase.
3. `agents` and `reviews` store the family: `BIFROST_FAMILY`, then the client, then the numeric suffix.
4. With `review_other_family = true`, compare against the family of every earlier round and refuse with `REVIEWER_FAMILY_UNKNOWN` when one cannot be determined.
5. `ready_work` leaves dropped phases out of its merged count, as `status` does.

## Acceptance criteria
- [ ] Red tests (e) and (g) of F1 exist and fail before the change.
- [ ] An author of round 1 cannot review round 2 written by somebody else.
- [ ] With `review_other_family = false`, an unknown family changes nothing.
- [ ] `status` and `ready_work` report the same merged count.
- [ ] The gates of `_common.md` pass, with their output in `request_review(tests=...)`.

## Skills
- Implementer: `tdd-guide`, `python-patterns`, `surgical-patch`.
- Reviewer: `code-reviewer`, `adversarial-reviewer`, `senior-security`.
