+++
id = "factory-3d"
title = "bifrost run: start, watch and stop the configured clients"
kind = "unit"
status = "active"
owner = "raldney"
area = "factory"
plan = "bifrost-software-factory"
priority = 1
branch = "feat/factory-3d-run-command"
depends_on = ["factory-3a", "factory-3b", "factory-3c"]
touches = [
  "bifrost/cli.py",
  "bifrost/factory_run.py",
  "docs/factory-runner.md",
  "tests/test_factory_run.py",
  "tests/test_cli.py",
]
created_at = "2026-12-28"
updated_at = "2026-12-28"
+++

# Unit factory-3d: bifrost run: start, watch and stop the configured clients

Read `docs/plans/factory/_common.md` first, then F3 in `docs/plans/software-factory.md`.

## Goal
One approved unit goes from `OPEN` to `APPROVED` with no human message in between, and nothing outlives the runner.

## What to build
1. New module `bifrost/factory_run.py` and the command `bifrost run`, with `--dry-run` and `--reset <phase>`. One runner per repository, one process at a time.
2. Start each client with `procs.py`, its environment and a new `BIFROST_RUN_TOKEN`. If no session registers the token in time, or it registers another id, kill the group and stop.
3. After each run compare the database state, store the fingerprint and park the phase (you own that storage; factory-3c takes the ids) as F3 "Progress" says. A client failure (login, network, quota) stops the runner and does not count against the phase.
4. A reviewer that ends without a verdict has its own review, and only that one, put back to `PENDING`.
5. One log per run, pruned to `log_keep`. Page `docs/factory-runner.md`: configuration, limits and how to stop it.

## Acceptance criteria
- [ ] Tests with a fake client: exits 0 with no progress, hangs, leaves a child, registers the wrong id, never registers, tries another phase, hits a client error, claims a review and dies.
- [ ] Timeout, stop file and Ctrl+C leave no process alive.
- [ ] `--dry-run` starts nothing.
- [ ] The real pilot (one low-risk phase) is run by the owner after the merge, not by the implementer.
- [ ] The gates of `_common.md` pass, with their output in `request_review(tests=...)`.

## Skills
- Implementer: `tdd-guide`, `senior-backend`, `chaos-engineering`.
- Reviewer: `code-reviewer`, `adversarial-reviewer`, `senior-security`.
