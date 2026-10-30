# ponte quickstart

`ponte` coordinates several coding agents (Claude, Gemini, Codex, ...) over one git repository. Each agent
takes a **phase** on its own branch and worktree, hands it in for **review**, and ponte enforces the rules
(scope, dirty tree, one lane at a time, merge actually present in git). It calls no LLM itself.

Requirements: `git`, [`uv`](https://docs.astral.sh/uv/), Python 3.14 (uv downloads it if missing). The target
repository should have an `origin` and an integration branch (the branch phases are cut from and merged into).

## Three commands

ponte is not published as a package yet (`pyproject.toml` has `package = false`), so there is no `uvx` or
`pipx` install. What works today is running it from a checkout:

```bash
# 1. install (once)
git clone <ponte-repo-url> ~/tools/ponte && cd ~/tools/ponte && uv sync --extra server
ln -s ~/tools/ponte/bin/ponte ~/.local/bin/ponte      # puts `ponte` on PATH (bin/ponte wraps uv run)

# 2. prepare your repository (run inside it)
cd ~/my-repo && ponte init

# 3. register ponte in the MCP clients installed on this machine
ponte connect --dry-run     # preview; drop --dry-run to register
```

Without the symlink, use `~/tools/ponte/bin/ponte ...` or, from the checkout, `PYTHONPATH=. uv run --extra server
python -m ponte --repo ~/my-repo ...` (plain `python -m ponte` fails outside the checkout directory).

`ponte init` creates `.ponte/config.toml` (every key commented, with its default), adds `.claude/worktrees/` to
`.gitignore`, and warns (without failing) if the repo has no `origin`. It never touches client configs; that is
`ponte connect`. It is idempotent; `--force` rewrites the config file.

## Describe the work: a phase card

A card is a Markdown file `ut-*.md` with TOML front matter. Put cards in one directory, e.g. `docs/plans/units/`:

```markdown
+++
id = "demo-1.1"
titulo = "Add greeting helper"
prioridade = 1
depende_de = []
toca = ["src/greeting.py", "tests/test_greeting.py"]
+++

# Unit 1.1

Create `src/greeting.py` with `hello(name)`. Prove it with `tests/test_greeting.py`.
```

`toca` is the scope: a review touching any other file is refused. Load the cards into the queue:

```bash
ponte plan sync docs/plans/units --base-branch main     # use your integration branch
ponte status                                            # demo-1.1 shows up as OPEN
ponte doctor                                            # checks the install and the registrations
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
5. **You (the owner):** merge the phase branch into the integration branch; ponte verifies it in git and marks the
   phase `MERGED`, which unblocks its dependents. `ponte merge` can run your integration script (see README).
