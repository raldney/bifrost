+++
id = "brain-5"
title = "Second Brain documentation, Obsidian setup guide and full verification"
kind = "unit"
status = "active"
owner = "raldney"
area = "brain"
plan = "bifrost-second-brain"
lane = "docs"
priority = 2
branch = "feat/brain-5"
depends_on = ["brain-3", "brain-4"]
touches = [
  "README.md",
  "docs/second-brain.md",
  "docs/plans/second-brain.md",
]
created_at = 2026-11-25
updated_at = 2026-11-25
+++

# Unit brain-5: Second Brain documentation, Obsidian setup guide and full verification

Read `docs/plans/brain/_common.md` and `docs/plans/second-brain.md` first.

## Scope
Document the Second Brain feature in `README.md` and a dedicated Obsidian setup guide, update
`docs/plans/second-brain.md` status, and run the complete verification gate across the entire
repository.

## What to build
1. **README section (`README.md`):**
   - Document `bifrost brain` commands, MCP tools (`journal` / `recall`), the clear boundary vs
     `remember` and ADRs, `~/.config/bifrost/config.toml` schema, security model (cross-project
     isolation, secret guard, heuristic limits), and quickstart snippet.
2. **Obsidian guide (new file under `docs/`):**
   - Step-by-step setup: `bifrost brain init ~/second-brain`, opening as an Obsidian Vault,
     understanding Folder Notes (`<project>.md`), `inbox/`, Backlinks for `supersedes`, sorting by
     `created` / `date`, weekly review via `bifrost brain digest`, and safe Git remote sync notes.
3. **Plan lifecycle update (`docs/plans/second-brain.md`):**
   - Update `updated_at` and cross-link the new Obsidian guide.

## Acceptance criteria
- [ ] `README.md` accurately matches implemented CLI flags, config keys, MCP tool signatures, and
  error codes.
- [ ] Obsidian setup guide covers init, vault layout, Properties, Backlinks, `inbox/`, and `digest`.
- [ ] Full repository gate passes with zero errors and zero warnings:
  `uv run pytest -q`, `uv run pyright`, `uv run ruff check bifrost tests`, and
  `uv run python -m bifrost docs check --strict`.
