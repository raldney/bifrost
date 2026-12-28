+++
id = "factory-2d"
title = "bifrost reconcile and the queue-versus-git check in doctor"
kind = "unit"
status = "active"
owner = "raldney"
area = "factory"
plan = "bifrost-software-factory"
priority = 1
branch = "feat/factory-2d-reconcile-command"
depends_on = ["factory-2c", "factory-4f"]
touches = [
  "bifrost/cli.py",
  "bifrost/connect.py",
  "tests/test_reconcile_cli.py",
  "tests/test_cli.py",
  "tests/test_connect.py",
  "tests/test_contract_json.py",
  "tests/test_owner_confirm.py",
]
created_at = "2026-12-28"
updated_at = "2026-12-28"
+++

# Unit factory-2d: bifrost reconcile and the queue-versus-git check in doctor

Read `docs/plans/factory/_common.md` first, then F2 in `docs/plans/software-factory.md`.

## Goal
The owner sees and fixes a queue that disagrees with git, with one command.

## What to build
1. `bifrost reconcile` prints the report; `--apply` asks at a terminal and is refused without one, like the merge.
2. `doctor` warns when queue and git disagree, using local refs only, and says how old the last fetch is.

## Acceptance criteria
- [ ] `--apply` without an interactive terminal writes nothing and exits with an error.
- [ ] `doctor` runs no fetch.
- [ ] Run on a **copy** of the `extrator-calculos` database, the report lists the 48 phases of the plan; attach the counts to the review.
- [ ] The gates of `_common.md` pass, with their output in `request_review(tests=...)`.

## Skills
- Implementer: `tdd-guide`, `python-patterns`, `verify-changes`.
- Reviewer: `code-reviewer`, `verify-and-stop`.
