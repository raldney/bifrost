+++
id = "factory-4b"
title = "Shared helper that runs a command and leaves no orphan"
kind = "unit"
status = "active"
owner = "raldney"
area = "factory"
plan = "bifrost-software-factory"
priority = 1
branch = "feat/factory-4b-process-group"
depends_on = []
touches = [
  "bifrost/procs.py",
  "tests/test_procs.py",
]
created_at = "2026-12-28"
updated_at = "2026-12-28"
+++

# Unit factory-4b: Shared helper that runs a command and leaves no orphan

Read `docs/plans/factory/_common.md` first, then F4 and F5 in `docs/plans/software-factory.md`.

## Goal
One place that runs a command with a deadline and kills its whole process group.

## What to build
1. New module `bifrost/procs.py`: run a list of arguments with `cwd`, environment and timeout, in its own session. Return exit code, duration, output tail and how it ended: finished, timed out or could not start.
2. On timeout or `KeyboardInterrupt`: SIGTERM to the group, a short grace period, then SIGKILL.
3. Bound the memory used by the output of a noisy command.

## Acceptance criteria
- [ ] A command that starts a child and hangs leaves neither alive.
- [ ] A child that ignores SIGTERM is killed.
- [ ] A missing binary is reported as could not start, not as exit 127.
- [ ] A command that closes its output but keeps running still times out.
- [ ] The gates of `_common.md` pass, with their output in `request_review(tests=...)`.

## Skills
- Implementer: `tdd-guide`, `python-patterns`, `bash-linux`.
- Reviewer: `code-reviewer`, `adversarial-reviewer`.
