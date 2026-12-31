+++
id = "brain-9"
title = "Brain long capture: stdin, --file and $EDITOR for brain log"
kind = "unit"
status = "active"
owner = "raldney"
area = "brain"
plan = "bifrost-second-brain"
lane = "capture"
priority = 2
branch = "feat/brain-9-long-capture"
depends_on = ["brain-8"]
touches = [
  "bifrost/brain.py",
  "bifrost/brain_cli.py",
  "tests/test_brain.py",
  "tests/test_cli_brain.py",
]
created_at = 2026-12-14
updated_at = 2026-12-14
+++

# Unit brain-9: capture longer than one command line

Read `docs/plans/brain/_comum.md` first. The secret guard and the size limits apply to every new input
path.

## What to build
1. `bifrost brain log -` reads the body from stdin; `--file <path>` reads it from a file; `--edit` opens
   `$EDITOR` on a temporary file and captures on save.
2. The body limit becomes a parameter of `check_draft`: the CLI may use a larger configurable limit
   (default 64 KiB); the MCP `journal` keeps `MAX_BODY_BYTES` (16 KiB). Oversized input fails naming the
   limit, and nothing is written.

## Acceptance criteria
- [ ] Stdin, file and editor each produce the same note shape as today's `brain log`.
- [ ] Secret-shaped content through stdin or a file is refused by the same guard as MCP `journal`.
- [ ] Empty stdin or an editor closed without saving writes nothing and exits non-zero with a clear
  message.
- [ ] Gates: `uv run pytest -q`, `uv run pyright`, `uv run ruff check bifrost tests`.
