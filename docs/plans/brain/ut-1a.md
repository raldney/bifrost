+++
id = "brain-1a"
title = "Trusted config, project binding, YAML codec, guards and atomic writer"
kind = "unit"
status = "active"
owner = "raldney"
area = "brain"
plan = "bifrost-second-brain"
lane = "core"
priority = 1
branch = "feat/brain-1a"
depends_on = []
touches = [
  "bifrost/brain_config.py",
  "bifrost/brain.py",
  "tests/conftest.py",
  "tests/test_brain.py",
]
created_at = 2026-11-25
updated_at = 2026-11-25
+++

# Unit brain-1a: Trusted config, project binding, YAML codec, guards and atomic writer

Read `docs/plans/brain/_common.md` and `docs/plans/second-brain.md` (D2, D3, D5) first.

## Scope
Deliver the foundational configuration, vault initialization, Obsidian-compatible YAML frontmatter
codec, security guards, and atomic note writer (without locking/auto-commit, which live in
`brain-1b`).

## What to build
1. **User config (`bifrost/brain_config.py`):**
   - Load `$XDG_CONFIG_HOME/bifrost/config.toml` (default `~/.config/bifrost/config.toml`,
     overridable via `BIFROST_USER_CONFIG`) with `tomllib`.
   - `[brain]` table: `vault_path: Path | None`, `auto_commit: bool = True`,
     `allow_cross_project_recall: bool = False`, `recent_in_prime: int = 5`.
   - `[brain.projects]` table: mapping of canonical resolved `repo_root` strings to sanitized
     project slugs (`[a-z0-9][a-z0-9._-]*`). Unknown keys/invalid types raise `BifrostError` with
     `code="BRAIN_CONFIG_INVALID"`.
   - Validate `vault_path` on every operation: refuse `/`, `$HOME`, symlinks on any path component,
     and overlap (`vault_root` inside `repo` or `repo` inside `vault_root`).
   - Isolate `BIFROST_USER_CONFIG` in `tests/conftest.py` (`_isolated_client_config` fixture) via
     `monkeypatch.delenv("BIFROST_USER_CONFIG", raising=False)`.
2. **Worktree-safe, collision-safe project binding (`bifrost/brain.py`):**
   - Resolve canonical `repo_root` via `connect.repo_root(repo)` normalized with `.resolve()`,
     lookup in `[brain.projects]`, fallback to `core.repo_name(repo)` sanitized.
   - Persist machine-local `slug -> canonical_repo_root` bindings in `<vault>/.brain/projects.json`
     (dir `0o700`, file `0o600`, written atomically). If a different canonical `repo_root` resolves
     to an already-bound slug not explicitly mapped in `[brain.projects]`, raise
     `BifrostError(..., code="BRAIN_PROJECT_COLLISION")`.
3. **Vault initialization (`init_vault`):**
   - Create `<vault>/`, `.brain/` (`0o700`), `projects/`, `inbox/`, `.gitignore` (`.brain/`,
     `**/.tmp.*`, `.obsidian/workspace*.json`, `.obsidian/cache`), `git init` (if not a repo) +
     initial commit (non-hanging env, identity fallback if unset), and write/update `[brain]` in
     the user config file. Do **not** generate `.base` or `daily/` files.
4. **Stdlib YAML frontmatter codec:**
   - Serialize Obsidian Properties compatible frontmatter: unquoted `date: YYYY-MM-DD`, unquoted
     `created: YYYY-MM-DDTHH:MM:SS`, single `project` key, `title`, `aliases: ["<title>"]`,
     `id` (8-hex `uuid4().hex[:8]`), `kind`, `status`, `author`, `phase`, `branch`, `source`,
     `tags`, optional `supersedes` / `supersedes_id`. Use `json.dumps(..., ensure_ascii=False)` for
     quoted scalars to prevent YAML injection on newlines/colons/quotes.
   - Parse both YAML block lists (`tags:\n  - a`) and inline flow lists (`[a, b]`), single/double/
     unquoted scalars, empty/`null`/`~` values, CRLF, and unknown human properties without crashing.
5. **Security guards & atomic writer:**
   - `_safe_vault_path(vault_root, rel_path)` rejecting symlinks on every component + containment
     check; open files with `O_NOFOLLOW` on POSIX.
   - Fail-closed secret-pattern guard (`BRAIN_SECRET_DETECTED`) scanning `title`, `body`, `tags`
     for private keys, AWS (`AKIA`/`ASIA`), GitHub (`gh[pousr]_`), GitLab (`glpat-`),
     OpenAI/Anthropic (`sk-`), Slack (`xox[baprs]-`), Stripe live keys, JWTs, `scheme://user:pass@`,
     `Authorization: Bearer`, and `secret/token/password = <16+ chars>` (never echo the secret).
   - Input validation (`BRAIN_INVALID_KIND`, `BRAIN_INVALID_INPUT`): `kind` in
     `decision|pitfall|meeting|note`, `title <= 160` single-line, `body <= 16 KiB`, `tags <= 10`
     items (`<= 40` chars each), `slug` ASCII `[a-z0-9-]` `<= 60` chars (fallback `"note"`).
   - Atomic write (`.tmp.<pid>.<rand>` in target dir → `fsync` → `os.replace` → best-effort parent
     dir `fsync`) creating `projects/<project>/YYYY-MM-DD-<slug>-<id8>.md` (with `[[<project>]]` in
     body header) and `projects/<project>/<project>.md` Folder Note on first project write.

## Acceptance criteria
- [ ] `init_vault` creates git repo, `.gitignore` with `.brain/`, `**/.tmp.*`,
  `.obsidian/workspace*.json`, and updates user config; idempotent if re-run.
- [ ] Main checkout, `.claude/worktrees/<branch>`, and sibling worktree resolve the identical
  project slug.
- [ ] Two distinct temp repos with the same folder name: first binds and writes; second fails with
  `BRAIN_PROJECT_COLLISION` unless mapped in `[brain.projects]`.
- [ ] Secret patterns fail closed with `BRAIN_SECRET_DETECTED`, write zero files, and do not echo
  the secret in the error message; normal text (false-positive corpus) passes.
- [ ] Symlinks in `vault_path` or note paths, path traversal (`..`), and overlapping `vault_path`
  (`/`, `$HOME`, inside repo, or containing repo) are refused.
- [ ] YAML round-trip passes for Obsidian block lists, flow lists, unquoted `date: YYYY-MM-DD`,
  empty keys (`supersedes:`), CRLF, unknown human properties, and YAML-injection payloads.
- [ ] `uv run pytest -q`, `uv run pyright`, and `uv run ruff check bifrost tests` pass cleanly.
