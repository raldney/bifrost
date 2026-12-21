+++
id = "brain-1b"
title = "Non-blocking vault lock, surgical git auto-commit and concurrency hardening"
kind = "unit"
status = "active"
owner = "raldney"
area = "brain"
plan = "bifrost-second-brain"
lane = "core"
priority = 1
branch = "feat/brain-1b"
depends_on = ["brain-1a"]
touches = [
  "bifrost/brain_git.py",
  "bifrost/brain.py",
  "tests/test_brain_git.py",
]
created_at = 2026-11-25
updated_at = 2026-11-25
+++

# Unit brain-1b: Non-blocking vault lock, surgical git auto-commit and concurrency hardening

Read `docs/plans/brain/_common.md` and `docs/plans/second-brain.md` (D4) first.

## Scope
Add cross-process locking (`vault.lock`) and rock-solid surgical Git auto-commit (`bifrost/brain_git.py`)
wired into `bifrost/brain.py` write operations, proven with real multi-process and Git failure
tests.

## What to build
1. **Non-blocking `vault.lock` context manager (`bifrost/brain_git.py` or `bifrost/brain.py`):**
   - Acquire `<vault>/.brain/vault.lock` via `fcntl.flock(fd, LOCK_EX | LOCK_NB)` polling every
     50 ms up to `timeout_s = 5.0` (monotonic clock, never `SIGALRM`). Raise
     `BifrostError(..., code="BRAIN_LOCK_TIMEOUT")` on expiry.
   - Provide a `try_lock` (single `LOCK_NB`) helper for non-blocking background tasks (`reindex`).
2. **Pre-flight Git checks (`bifrost/brain_git.py`):**
   - Resolve `git_dir` via `git rev-parse --git-dir`.
   - Refuse auto-commit cleanly (return `committed=False` + clear `commit_warning`, **never raise**
     after the `.md` file is already written!) if:
     - Not a git repo, or any of `MERGE_HEAD`, `REBASE_HEAD`, `rebase-merge`, `rebase-apply`,
       `CHERRY_PICK_HEAD`, `BISECT_LOG` exist in `git_dir`.
     - Unmerged files exist (`git ls-files -u`).
     - Detached `HEAD` (`git symbolic-ref -q HEAD` fails).
     - Any target path is already staged (`git diff --cached --name-only -- <targets>`).
3. **Surgical commit (`commit_targets`):**
   - Every git subprocess uses `stdin=subprocess.DEVNULL`, `timeout=5`,
     `GIT_TERMINAL_PROMPT=0`, `GCM_INTERACTIVE=never`,
     `-c commit.gpgsign=false -c tag.gpgsign=false -c core.hooksPath=/dev/null`, and fallback
     `-c user.name=bifrost -c user.email=bifrost@local` only when user identity is unset.
   - When `HEAD` exists: run `git add -N -- <targets>` then
     `git commit --only --no-verify -m "journal(<project>): <kind> - <title>" -- <targets>`.
     On any commit error or timeout, run `git reset -- <targets>` so the human's git index stays
     spotless, and return `(False, commit_warning)`.
   - When `HEAD` is unborn: commit only if `git diff --cached --name-only` is completely empty;
     otherwise return `(False, commit_warning)`.
4. **Wire into `bifrost/brain.py`:**
   - Wrap note writes in `vault.lock`.
   - Return `committed: bool` and `commit_warning: str` (empty string on success; never `"warning"`).

## Acceptance criteria
- [ ] 4 parallel OS processes (`multiprocessing`) writing to the same Vault produce 4 `.md` files
  and 4 clean commits with zero `.git/index.lock` or lock errors.
- [ ] Lock timeout test: holding `vault.lock` in another process causes `BRAIN_LOCK_TIMEOUT` within
  configured timeout.
- [ ] Pre-staged unrelated file AND unstaged human edits in other Vault files remain untouched
  after `journal()` commits (`git log -1 --stat` lists only the new note and `<project>.md` on
  first write).
- [ ] `commit.gpgsign=true`, failing global hook (`core.hooksPath`), and unset `user.name`/
  `user.email` all succeed in `< 5 s` without hanging.
- [ ] Mid-rebase (real conflicted rebase fixture) and detached `HEAD` preserve the `.md` on disk
  and return `committed=False` + non-empty `commit_warning`.
- [ ] Failure-injection test simulating `git commit` failure/timeout confirms `git reset` cleans up
  `git add -N` entries and preserves human's staged files.
- [ ] `uv run pytest -q`, `uv run pyright`, and `uv run ruff check bifrost tests` pass cleanly.
