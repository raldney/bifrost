+++
id = "brain-2"
title = "SQLite standalone FTS5 index, incremental reindex, supersedes and rate limiting"
kind = "unit"
status = "active"
owner = "raldney"
area = "brain"
plan = "bifrost-second-brain"
lane = "core"
priority = 1
branch = "feat/brain-2"
depends_on = ["brain-1b"]
touches = [
  "bifrost/brain_index.py",
  "bifrost/brain.py",
  "tests/test_brain_index.py",
]
created_at = 2026-11-25
updated_at = 2026-11-25
+++

# Unit brain-2: SQLite standalone FTS5 index, incremental reindex, supersedes and rate limiting

Read `docs/plans/brain/_common.md` and `docs/plans/second-brain.md` (D5, D6) first.

## Scope
Build the rebuildable SQLite + standalone contentful FTS5 search index (`bifrost/brain_index.py`)
and wire `recall`, `digest`, `reindex`, `supersedes`, UTC rate limiting, and 5-min deduplication
into `bifrost/brain.py` so both MCP (`brain-3`) and CLI (`brain-4`) consume a clean domain API.

## What to build
1. **Database schema (`bifrost/brain_index.py`):**
   - `.brain/index.db` (WAL mode, `0o600`, `busy_timeout = 5000`).
   - `meta(key TEXT PRIMARY KEY, value TEXT NOT NULL)` storing `last_reindex_ts`.
   - `notes(path TEXT PRIMARY KEY, id TEXT NOT NULL, project TEXT NOT NULL, kind TEXT NOT NULL, status TEXT NOT NULL, date TEXT NOT NULL, created TEXT NOT NULL, created_ts REAL NOT NULL, author TEXT NOT NULL, phase TEXT NOT NULL, branch TEXT NOT NULL, source TEXT NOT NULL, tags TEXT NOT NULL, title TEXT NOT NULL, body TEXT NOT NULL, supersedes_id TEXT NOT NULL, mtime_ns INTEGER NOT NULL, size INTEGER NOT NULL, sha1 TEXT NOT NULL)`
     with non-unique indexes on `(id)` and `(project, created_ts)`.
   - **Standalone contentful FTS5** (no external-content triggers):
     `notes_fts USING fts5(path UNINDEXED, title, body, tags, project, tokenize='unicode61 remove_diacritics 2')`.
     Every upsert/delete updates `notes` and `notes_fts` (`DELETE FROM notes_fts WHERE path = ?` +
     `INSERT`) inside the same SQLite transaction.
2. **Safe query & effective status:**
   - Sanitize FTS5 queries by tokenizing `\w+` and wrapping each token in `"..."` (escaping `"` →
     `""`). Always filter `project` and `kind` via SQL `WHERE`, never inside `MATCH`.
   - Effective status: report `superseded` when `notes.status == "superseded"` OR an active note in
     the same `project` has `supersedes_id == notes.id`.
   - Support `recall()` (search mode + `note_id` fetch with `project` enforcement and
     `allow_cross_project` flag, returning `BRAIN_NOTE_NOT_FOUND` on out-of-scope IDs) and
     `recent_titles(project, limit)` for `prime()`, plus `digest(days, project)` for CLI.
3. **Fast incremental `reindex()` & locked corrupt-DB recovery:**
   - Walk `projects/` and `inbox/` with `os.walk(..., followlinks=False)`, skipping symlinks,
     `<project>.md` folder notes, `.tmp.*`, and files `> 1 MiB`.
   - Fast path: skip files whose `(mtime_ns, size)` match `notes` without reading content.
   - Index human notes in `projects/` and `inbox/` even without `id` or frontmatter (fallback
     `id = sha1(rel_path)[:8]`, title from H1 or stem, project/kind from path).
   - Remove DB rows for deleted files; update `meta.last_reindex_ts`.
   - On `recall()`, run incremental `reindex()` only if `now - last_reindex_ts >= 5.0` using
     non-blocking `try_lock` (skip cleanly if a writer holds `vault.lock`).
   - If `index.db` is corrupt (`sqlite3.DatabaseError`), acquire exclusive `vault.lock`, rebuild
     into `.brain/index.db.tmp`, and `os.replace()` atomically.
4. **Rate limiting, 5-min dedup & `supersedes` validation (`bifrost/brain.py`):**
   - Rate limit per `author` via `created_ts` UTC epoch: max 10 writes/60 s and 50 writes/3600 s →
     `BRAIN_RATE_LIMITED`.
   - 5-min duplicate dedup on `(project, title, sha1(body))` returning the existing note ID/path.
   - Validate `supersedes` target exists in `current_project` (never mutate the old `.md`).
   - Expose `diagnostics(vault_root)` helper for `doctor` (checks duplicate `id`s, untracked `.md`
     files, index readability).

## Acceptance criteria
- [ ] Portuguese diacritic search (`decisao` → `decisão`) matches; punctuation queries
  (`"ut-04"`, `"C++"`, `"no-ff"`, `"a:b"`, unmatched quotes) never raise `OperationalError`.
- [ ] Duplicated `.md` file with identical frontmatter `id` keeps both paths searchable without
  thrashing; `diagnostics()` reports the duplicate `id`.
- [ ] Rename and delete of `.md` files sync cleanly and pass
  `INSERT INTO notes_fts(notes_fts) VALUES('integrity-check')`.
- [ ] Human notes in `projects/` and `inbox/` without `id` or frontmatter index cleanly; symlinks
  and files `> 1 MiB` are skipped.
- [ ] `supersedes` reports older note as `superseded` in queries without modifying the old `.md`
  file.
- [ ] 11th write within 60 s (injected UTC `now`) raises `BRAIN_RATE_LIMITED`; identical write
  within 5 min deduplicates cleanly.
- [ ] Corrupting `index.db` with random bytes recovers cleanly under exclusive `vault.lock` with
  zero data loss.
- [ ] `uv run pytest -q`, `uv run pyright`, and `uv run ruff check bifrost tests` pass cleanly.
