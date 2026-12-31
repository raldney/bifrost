+++
id = "brain-6"
title = "Brain correctness: local timezone, index schema version, active-only search"
kind = "unit"
status = "active"
owner = "raldney"
area = "brain"
plan = "bifrost-second-brain"
lane = "core"
priority = 1
branch = "fix/brain-6-correctness"
depends_on = []
touches = [
  "bifrost/brain.py",
  "bifrost/brain_cli.py",
  "bifrost/brain_index.py",
  "tests/test_brain.py",
  "tests/test_brain_index.py",
  "tests/test_cli_brain.py",
  "tests/test_server.py",
]
created_at = 2026-12-14
updated_at = 2026-12-14
+++

# Unit brain-6: correctness fixes

Read `docs/plans/brain/_comum.md` first. TDD, stdlib only, security invariants B-01..B-04 intact.

## What to build
1. **Local timezone.** `journal_note` (`bifrost/brain.py`) and `_write_loose` (`bifrost/brain_cli.py`)
   take `datetime.now(UTC)` today, and `_note_meta` writes `date = now.date()` and a naive `created`. A note
   written at 21:00 in America/Sao_Paulo gets the next day's date. Use the local time
   (`datetime.now().astimezone()`): the file name and `date` follow the local date, `created` carries the
   offset. Notes already on disk with a naive `created` keep parsing and keep their `created_ts`.
2. **Index schema version.** `bifrost/brain_index.py` stamps `PRAGMA user_version`. When the stored
   version differs, or the query fails with `sqlite3.OperationalError` from a stale schema, the index
   rebuilds from the Markdown vault through the existing `_rebuild`, instead of failing until `index.db` is
   deleted by hand. Today `with_index` rebuilds only on corruption.
3. **Active-only by default.** `SearchQuery` gains a status filter; `search` and `digest` return only notes
   whose effective status (`_EFFECTIVE_STATUS`) is `active` unless the caller asks for all. `recent_titles`
   is unchanged. The CLI `search` gets `--all-status`; MCP `recall` keeps its signature and defaults to
   active.

## Acceptance criteria
- [ ] A note written at 21:00 -03:00 has that local date in its file name and `date`, and `created` with
  the `-03:00` offset; a legacy note with a naive `created` still indexes with the same `created_ts`.
- [ ] An index created with the previous schema (no `user_version`) is rebuilt automatically on first
  use; no manual `rm index.db`, no note lost.
- [ ] A superseded decision is absent from default search and digest; `--all-status` returns it with
  `status = superseded`.
- [ ] Cross-project isolation (B-01) has a regression test with the new default filter.
- [ ] Gates: `uv run pytest -q`, `uv run pyright`, `uv run ruff check bifrost tests`.
