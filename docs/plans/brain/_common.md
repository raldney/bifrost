# Common execution rules — `bifrost-second-brain`

Read the master plan in `docs/plans/second-brain.md` before starting any unit. Every unit in this
plan follows these non-negotiable rules:

1. **Workflow (bifrost):** `ready_work` → `start_phase` → work strictly inside `touches` on the
   phase worktree/branch → commit (never `Co-Authored-By`, never push) → `request_review` (with
   `summary` and `tests`) → wait for review verdict (`inbox`) → `ack`. Never merge yourself.
2. **TDD (red test first):** write failing tests before production code; include negative,
   security, concurrency, and failure-injection tests listed in the unit's acceptance criteria.
3. **Zero runtime dependencies in core:** Python 3.14 stdlib only (`sqlite3`, `tomllib`, `fcntl`,
   `subprocess`, `hashlib`, `pathlib`, `re`, `dataclasses`, `json`). Never add dependencies to
   `pyproject.toml`.
4. **Code quality gates (must all pass before `request_review`):**
   - `uv run pytest -q`
   - `uv run pyright` (strict mode)
   - `uv run ruff check bifrost tests` (`C901 <= 10`, `PLR0913 <= 5`, no new `# noqa: PLR0913`)
5. **Security invariants (ARB blockers — never weaken):**
   - `B-01`: `allow_cross_project_recall` defaults to `false`; MCP `recall(note_id=...)` enforces
     `note.project == current_project` unless cross-project recall is opted in AND `all_projects=True`.
   - `B-02`: Bind each project slug to canonical resolved `repo_root` in `.brain/projects.json`;
     refuse collisions with `[BRAIN_PROJECT_COLLISION]`.
   - `B-03`: Never mutate shared `daily/*.md` in v1; commit only newly created files via surgical
     `git commit --only --no-verify`; use `commit_warning` (never `"warning"`).
   - `B-04`: `_with_log` in `bifrost/server.py` redacts inputs, outputs, AND exception messages
     for `journal` and `recall`.
6. **Clean boundaries:** never import `brain` modules from `bifrost/core.py` or modify
   `bifrost/config.py`. User config lives exclusively in `$XDG_CONFIG_HOME/bifrost/config.toml`
   (overridable via `BIFROST_USER_CONFIG`).
7. **Review summary:** in `request_review`, report what changed, exact test commands and results,
   security/edge-case tests verified, and anything left unverified.
