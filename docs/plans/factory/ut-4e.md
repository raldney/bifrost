+++
id = "factory-4e"
title = "Gate with a deadline, one run at a time, errors apart from failures"
kind = "unit"
status = "active"
owner = "raldney"
area = "factory"
plan = "bifrost-software-factory"
lane = "core"
priority = 1
branch = "feat/factory-4e-gate-hardening"
depends_on = ["factory-1b", "factory-4a", "factory-4b", "factory-4c", "factory-4d"]
touches = [
  "bifrost/config.py",
  "bifrost/core.py",
  "bifrost/init.py",
  "tests/test_gate_hardening.py",
  "tests/test_config.py",
  "tests/test_contract_json.py",
  "tests/test_core.py",
  "tests/test_gate_evidence.py",
  "tests/test_init.py",
  "tests/test_review_single_and_gate.py",
]
created_at = "2026-12-28"
updated_at = "2026-12-29"
+++

# Unit factory-4e: Gate with a deadline, one run at a time, errors apart from failures

Read `docs/plans/factory/_common.md` first, then F4 in `docs/plans/software-factory.md`.

## Goal
The gate never runs twice for the same head, never hangs a client and never blames the change for its own breakage.

## What to build
1. **Stop first** if factory-4a says the synchronous gate does not hold for a required client: report to the owner, decision 11 has to be revisited.
2. A file lock per phase under the state directory: a second `request_review` gets `REVIEW_GATE_BUSY`. The same head with an open review returns that review without running the gate.
3. `[review_gate].total_timeout_s` over `commands`, `verify` and `checks`: optional, with no total limit by default
   (owner's decision, 2026-12-29). It applies only when configured. Commands run with `procs.py`.
4. `REVIEW_GATE_ERROR` (could not run, timed out) apart from `REVIEW_GATE_FAILED`.
5. Gate, `critical_paths` and `empty_touches` come from `policy.py`; the review stores where they came from and what `evidence.py` found.
6. Column `reviews.changed_lines`, from `git diff --shortstat` with `LC_ALL=C`.

## Acceptance criteria
- [ ] Two processes asking for the same phase start one gate.
- [ ] Without `total_timeout_s` the gate has no total limit; with it, a gate that passes it ends in `REVIEW_GATE_ERROR`.
- [ ] A killed holder does not leave the lock stuck.
- [ ] No SQLite write transaction is open while a command runs.
- [ ] A review sent back can be requested again on a new head, and on the same head the gate runs again.
- [ ] A phase that edits `.bifrost/config.toml` is judged by the base's version.
- [ ] The gates of `_common.md` pass, with their output in `request_review(tests=...)`.

## Skills
- Implementer: `tdd-guide`, `senior-backend`, `surgical-patch`.
- Reviewer: `code-reviewer`, `adversarial-reviewer`, `senior-security`.
