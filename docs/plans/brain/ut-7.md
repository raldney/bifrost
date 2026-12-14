+++
id = "brain-7"
title = "Brain maintenance CLI: supersede/archive and inbox triage"
kind = "unit"
status = "active"
owner = "raldney"
area = "brain"
plan = "bifrost-second-brain"
lane = "cli"
priority = 1
branch = "feat/brain-7-maintenance-cli"
depends_on = ["brain-6"]
touches = [
  "bifrost/brain.py",
  "bifrost/brain_cli.py",
  "bifrost/brain_git.py",
  "bifrost/brain_index.py",
  "tests/test_brain.py",
  "tests/test_brain_git.py",
  "tests/test_brain_index.py",
  "tests/test_cli_brain.py",
]
created_at = 2026-12-14
updated_at = 2026-12-14
+++

# Unit brain-7: human maintenance without MCP

Read `docs/plans/brain/_comum.md` first. History stays immutable: retiring a note writes a new note that
references the old id, never edits the old file.

## What to build
1. **Supersede and archive from the CLI.**
   - `bifrost brain supersede <note-id> --by <new-note-id>` mirrors the MCP `supersedes` path: a new note
     with `supersedes`/`supersedes_id`, the same secret guard and the same surgical auto-commit.
   - `bifrost brain archive <note-id> [--reason TEXT]` writes a note with `archives` / `archives_id`.
     `archived` is a new effective status: `_EFFECTIVE_STATUS` in `bifrost/brain_index.py` reports
     `archived` for a note referenced by an active archive note, the same way it computes `superseded`.
2. **Inbox triage.** `bifrost brain triage` lists `inbox/` notes, oldest first. The non-interactive form
   `bifrost brain triage --note <id> --project <slug> [--kind <kind>] [--tags a,b]` moves the note into
   `projects/<slug>/`, sets `kind`/`tags`, adds the `[[<slug>]]` hub link, and commits the move in one
   commit through `bifrost/brain_git.py` (the existing `commit_targets` commits only new files; it needs a
   rename-aware variant).

## Acceptance criteria
- [ ] Supersede and archive from the CLI leave the old file byte-identical; default search no longer
  returns it, `--all-status` returns it as `superseded` / `archived`.
- [ ] Triage moves the note, sets kind/tags and the hub link, in a single commit; an interrupted triage
  leaves no half-moved note and no commit.
- [ ] Unknown note id, unknown project and invalid kind fail with a named error code and write nothing.
- [ ] Gates: `uv run pytest -q`, `uv run pyright`, `uv run ruff check bifrost tests`.
