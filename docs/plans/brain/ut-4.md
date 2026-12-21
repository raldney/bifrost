+++
id = "brain-4"
title = "CLI bifrost brain subcommands and doctor diagnostics"
kind = "unit"
status = "active"
owner = "raldney"
area = "brain"
plan = "bifrost-second-brain"
lane = "cli"
priority = 1
branch = "feat/brain-4"
depends_on = ["brain-2"]
touches = [
  "bifrost/brain_cli.py",
  "bifrost/cli.py",
  "tests/test_cli_brain.py",
]
created_at = 2026-11-25
updated_at = 2026-11-25
+++

# Unit brain-4: CLI `bifrost brain` subcommands and `doctor` diagnostics

Read `docs/plans/brain/_common.md` and `docs/plans/second-brain.md` (D8) first.

## Scope
Deliver the human-facing CLI (`bifrost brain init|log|search|digest|reindex`) in `bifrost/brain_cli.py`,
wire it into `bifrost/cli.py` via `_NO_DB` (so commands work outside any git repository), and add
`_verify_brain()` to `bifrost doctor`.

## What to build
1. **CLI module (`bifrost/brain_cli.py`):**
   - Keep complexity low (`C901 <= 10`) by isolating subparser registration and handlers from
     `bifrost/cli.py`.
   - `bifrost brain init <vault_path>`: runs `init_vault`, prints created vault path and config
     location.
   - `bifrost brain log [TEXT] [-k/--kind d|p|m|n|decision|pitfall|meeting|note] [--title T] [--project P] [--tag T ...]`:
     - Supports **3-second positional capture**: `bifrost brain log "usar redis TTL 5m pq..."`
       (infers `project` from `cwd` if inside a git repo, defaults `kind="note"`, derives title from
       first sentence/line truncated to 160 chars).
     - Outside any git repo without `--project`: routes to `inbox/` when `kind == "note"`, else
       raises `BifrostError(..., code="BRAIN_PROJECT_REQUIRED")`.
   - `bifrost brain search <query> [--project P] [--kind K] [--all] [--limit N] [--json]`:
     CLI always allows `--all` (trusted local human).
   - `bifrost brain digest [--days 7] [--project P]`: prints chronological Markdown summary grouped
     by date/project/kind for daily and weekly human review.
   - `bifrost brain reindex`: forces full `reindex()` and prints summary counts.
2. **Wire into `bifrost/cli.py`:**
   - Register `"brain"` in `_NO_DB` so `init`, `log`, `search --all`, `digest`, and `reindex` never
     require a git repo or create a `state.db`.
   - Add `_verify_brain()` to `doctor` following `_verify_sync()`: returns `[]` when `[brain]` is
     not configured; when configured, returns `list[connect.Check]` verifying vault directory, git
     repo health, `index.db` readability, plus warnings (`warning=True`) for duplicate `id`s or
     untracked `.md` files.

## Acceptance criteria
- [ ] `bifrost brain init`, `search --all`, `digest`, and `reindex` succeed in `tmp_path` with no
  `.git` directory and create zero files in `~/.local/state/bifrost`.
- [ ] `bifrost brain log "quick thought"` succeeds with 1 positional argument (routes to project
  inside a git repo, or to `inbox/` outside a git repo); `log -k d "decision"` outside a git repo
  without `--project` fails with `BRAIN_PROJECT_REQUIRED`.
- [ ] `bifrost brain search` supports `--all` and `--json` output; `digest` groups entries cleanly
  by date/project/kind.
- [ ] `bifrost doctor` emits no brain checks when unconfigured, passes when healthy, and surfaces
  warnings on duplicate `id` or untracked `.md` notes.
- [ ] `uv run pytest -q`, `uv run pyright`, and `uv run ruff check bifrost tests` pass cleanly.
