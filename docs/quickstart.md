# bifrost quickstart

`bifrost` coordinates several coding agents (Claude, Gemini, Codex, ...) over one git repository. Each agent
takes a **phase** on its own branch and worktree, hands it in for **review**, and bifrost enforces the rules
(scope, dirty tree, one lane at a time, merge actually present in git). It calls no LLM itself.

Requirements: `git`, [`uv`](https://docs.astral.sh/uv/), Python 3.14 (uv downloads it if missing). The target
repository should have an `origin` and an integration branch (the branch phases are cut from and merged into).

## Three commands

bifrost is not published as a package yet (`pyproject.toml` has `package = false`), so there is no `uvx` or
`pipx` install. What works today is running it from a checkout:

```bash
# 1. install (once)
git clone git@github.com:raldney/bifrost.git ~/tools/bifrost && cd ~/tools/bifrost && uv sync --extra server
ln -s ~/tools/bifrost/bin/bifrost ~/.local/bin/bifrost      # puts `bifrost` on PATH (bin/bifrost wraps uv run)

# 2. prepare your repository (run inside it)
cd ~/my-repo && bifrost init && bifrost install-hook

# 3. register bifrost in the MCP clients installed on this machine
bifrost connect --dry-run     # preview; drop --dry-run to register
```

Without the symlink, use `~/tools/bifrost/bin/bifrost ...` or, from the checkout, `PYTHONPATH=. uv run --extra server
python -m bifrost --repo ~/my-repo ...` (plain `python -m bifrost` fails outside the checkout directory).

`bifrost init` creates `.bifrost/config.toml` (every key commented, with its default), adds `.claude/worktrees/` to
`.gitignore`, and warns (without failing) if the repo has no `origin`. It never touches client configs; that is
`bifrost connect`. It is idempotent; `--force` rewrites the config file. `bifrost install-hook` adds a
`pre-commit` that refuses a commit touching files outside the current phase's scope.

## Describe the work: a unit file

A unit is a Markdown file `ut-*.md` with TOML front matter. Put unit files in one directory, e.g. `docs/plans/units/`:

```markdown
+++
id = "demo-1.1"
title = "Add greeting helper"
priority = 1
depends_on = []
touches = ["src/greeting.py", "tests/test_greeting.py"]
+++

# Unit 1.1

Create `src/greeting.py` with `hello(name)`. Prove it with `tests/test_greeting.py`.
```

`touches` is the scope: a commit or a review touching any other file is refused. Load the cards into the queue:

```bash
bifrost plan sync docs/plans/units --base-branch main     # use your integration branch
bifrost status                                            # demo-1.1 shows up as OPEN
bifrost doctor                                            # checks the install and the registrations
```

## The cycle

Agents drive it through MCP tools (the CLI has `claim` and `submit` for the reviewer side; see the README):

1. **Implementer:** `ready_work` lists what is unblocked -> `start_phase(phase_id="demo-1.1")` reserves it and
   returns `branch`, `worktree`, `touches` and the card text. Work only inside `touches` and commit everything.
2. **Implementer:** `request_review(summary, tests, cwd=<worktree>)`. `tests` is the commands you ran and their
   result. Refused if the tree is dirty, there is no new commit, or a file is outside `touches`.
3. **Reviewer:** `list_pending` -> `claim_review(review_id)` -> `submit_review(review_id, verdict, notes,
   findings)` with verdict `approved`, `changes_requested` (needs `findings`), `blocked` (needs `notes`) or
   `merged`.
4. **Implementer:** `inbox` for the verdict, then `ack(review_id)`. On `changes_requested`, fix, commit, and call
   `request_review` again.
5. **You (the owner):** `bifrost merge demo-1.1` in your own terminal (it asks `y/N`). bifrost checks the approved
   head, merges with `--no-ff`, checks the merged result, pushes, verifies the merge in git and marks the phase `MERGED`, which unblocks its
   dependents. See the README for `[merge]` checks and hooks.
