+++
id = "factory-4a"
title = "Measure MCP timeouts and environment passing per client"
kind = "unit"
status = "active"
owner = "raldney"
area = "factory"
plan = "bifrost-software-factory"
priority = 1
branch = "feat/factory-4a-client-spike"
depends_on = []
touches = [
  "docs/runbooks/mcp-client-limits.md",
  "tests/manual/slow_mcp_server.py",
]
created_at = "2026-12-28"
updated_at = "2026-12-28"
+++

# Unit factory-4a: Measure MCP timeouts and environment passing per client

Read `docs/plans/factory/_common.md` first, then F4 "Prerequisite spike" and decision 11 in `docs/plans/software-factory.md`.

## Goal
Know, by measuring, whether the gate can stay synchronous (decision 11) and whether the runner can isolate a client.

## What to build
1. A small MCP server whose tool sleeps N seconds and returns the environment variables it received.
2. For `claude`, `codex` and `agy`, plus `gemini` and `opencode` when they run on this machine: the real tool-call timeout, the setting that changes it, its maximum, and which of the five `BIFROST_*` variables of F3 arrive.
3. Runbook `docs/runbooks/mcp-client-limits.md` (`kind = "runbook"`): client version, command, observed result, and a verdict on decision 11. Restore any client configuration you change.

## Acceptance criteria
- [ ] Each claim has the command and the output that prove it; what was not measured is written as not measured.
- [ ] The runbook ends with one line: synchronous gate holds, or does not, and for which client.
- [ ] The probe is not collected by pytest and holds no credential.
- [ ] The gates of `_common.md` pass, with their output in `request_review(tests=...)`.

## Skills
- Implementer: `strict-api`, `mcp-server-builder`, `verify-and-stop`.
- Reviewer: `adversarial-reviewer`, `verify-and-stop`.
