# Common Rules (`_common.md`)

Place this file in your units directory (e.g. `docs/plans/units/_common.md`). `bifrost plan sync` points every phase's instructions to it.

---

## 1. Workspace & Git
- Work **only** inside the `worktree` path returned by `start_phase`. Never edit files on `main` or the integration branch.
- Edit **only** files matching your phase's `touches` globs.
- Commit all changes before calling `request_review`. Leave `git status` clean.
- Never merge, push to `main`, or run `git push --force`.

## 2. Verification Before `request_review`
Replace these placeholders with your repository's actual commands:
```bash
# Tests
pytest -q
# Lint & format
ruff check .
# Typecheck
pyright
```
Paste the exact commands run and their observed counts/results into `request_review(tests=...)`.

## 3. Code & Docs Hygiene
- Keep changes minimal and scoped to the unit's acceptance criteria.
- Preserve existing comments and docstrings unrelated to your change.
- Never commit secrets, `.env` files, or machine-specific paths.
