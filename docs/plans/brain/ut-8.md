+++
id = "brain-8"
title = "Brain doctor checks and backup warning: unpushed commits, stale inbox, skipped files"
kind = "unit"
status = "active"
owner = "raldney"
area = "brain"
plan = "bifrost-second-brain"
lane = "ops"
priority = 1
branch = "feat/brain-8-doctor-backup"
depends_on = ["brain-7"]
touches = [
  "bifrost/brain.py",
  "bifrost/brain_cli.py",
  "bifrost/brain_git.py",
  "bifrost/brain_index.py",
  "docs/second-brain.md",
  "tests/test_brain_git.py",
  "tests/test_brain_index.py",
  "tests/test_cli_brain.py",
]
created_at = 2026-12-14
updated_at = 2026-12-14
+++

# Unit brain-8: doctor and backup safety net

Read `docs/plans/brain/_comum.md` first. bifrost still never pushes or pulls: this unit makes the risk
visible, it does not automate sync.

## What to build
1. **New checks in `bifrost doctor`.** The brain checks live in `brain_cli.verify` (there is no
   `bifrost brain doctor` and this unit does not add one). Add warnings for:
   - commits not pushed to the upstream (count and age of the oldest), and no remote configured;
   - inbox notes older than N days (config key, default 14);
   - Markdown files over `MAX_FILE_BYTES` that the index skips today without saying so;
   - wikilinks that resolve to no note.
   The git queries go in `bifrost/brain_git.py`.
2. **Guide.** `docs/second-brain.md` gains the sync options (git remote with a post-commit push hook,
   Obsidian Sync, Syncthing) and a restore drill: clone the vault, `bifrost brain reindex`, check counts.

## Acceptance criteria
- [ ] A vault with 3 unpushed commits: doctor reports the count and the oldest age; a vault without a
  remote reports it; a clean vault has no brain warning.
- [ ] A file over 1 MiB and a broken wikilink each surface as a named warning.
- [ ] The restore drill is executed once in a test against a fixture vault copy.
- [ ] bifrost runs no push or pull; the warning text says which git command to run by hand.
- [ ] Gates: `uv run pytest -q`, `uv run pyright`, `uv run ruff check bifrost tests`.
