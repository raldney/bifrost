+++
id = "factory-7"
title = "Documentation of what F0 to F6 changed"
kind = "unit"
status = "active"
owner = "raldney"
area = "factory"
plan = "bifrost-software-factory"
priority = 3
branch = "feat/factory-7-docs"
depends_on = ["factory-0e", "factory-2d", "factory-4f", "factory-5b", "factory-6"]
touches = [
  "README.md",
  "SECURITY.md",
  "docs/quickstart.md",
  "docs/tui.md",
  "docs/agent-howto.md",
  "examples/agents/**",
]
created_at = "2026-12-28"
updated_at = "2026-12-28"
+++

# Unit factory-7: Documentation of what F0 to F6 changed

Read `docs/plans/factory/_common.md` first, then "Units" in `docs/plans/software-factory.md`.

## Goal
The README and the agent guides describe the merged behaviour.

## What to build
1. Read the `summary` of each merged factory review: every unit lists there its new commands, keys, fields and error codes.
2. Update the README tables, the agent guides and `docs/agent-howto.md`. The runner has its own page, from factory-3d.

## Acceptance criteria
- [ ] Every command and key cited exists: run it, or point to its reader in `bifrost/config.py`.
- [ ] `bifrost docs check` reports 0 errors and no new warning.
- [ ] Nothing deferred by decision 16 is described as available.
- [ ] The gates of `_common.md` pass, with their output in `request_review(tests=...)`.

## Skills
- Implementer: `writing-guidelines`, `documentation-templates`, `strict-api`.
- Reviewer: `code-reviewer`, `strict-api`.
