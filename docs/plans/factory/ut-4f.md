+++
id = "factory-4f"
title = "connect and doctor set and check the client timeout"
kind = "unit"
status = "active"
owner = "raldney"
area = "factory"
plan = "bifrost-software-factory"
priority = 2
branch = "feat/factory-4f-client-timeouts"
depends_on = ["factory-4a", "factory-4e"]
touches = [
  "bifrost/connect.py",
  "tests/test_connect.py",
  "tests/test_en_sync_migrate.py",
  "tests/test_migrate.py",
]
created_at = "2026-12-28"
updated_at = "2026-12-29"
+++

# Unit factory-4f: connect and doctor set and check the client timeout

Read `docs/plans/factory/_common.md` first, then F4 in `docs/plans/software-factory.md`.

## Goal
A registered client waits longer than the gate's total deadline, or as long as proved possible when there is none.

## What to build
1. `connect` writes a timeout above `total_timeout_s` with the mechanism the runbook of factory-4a proved for each client.
   `total_timeout_s` is optional (owner's decision, 2026-12-29): without it, write the highest value that runbook proved
   for the client.
2. `doctor` flags a registration whose timeout is below the gate's deadline, when one is configured, and warns when the base has no config or it differs from the main checkout.
3. Where the client has no such setting, `connect` says so and changes nothing.

## Acceptance criteria
- [ ] `connect --dry-run` shows the timeout and writes nothing.
- [ ] Without `total_timeout_s`, `doctor` does not report a missing deadline.
- [ ] An existing client configuration keeps every key bifrost does not own, and has its `.bifrost.bak`.
- [ ] No test touches a real client configuration.
- [ ] The gates of `_common.md` pass, with their output in `request_review(tests=...)`.

## Skills
- Implementer: `tdd-guide`, `strict-api`, `surgical-patch`.
- Reviewer: `code-reviewer`, `strict-api`.
