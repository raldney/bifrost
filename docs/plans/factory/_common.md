# Common execution rules: `bifrost-software-factory`

Every `factory-*` unit follows these rules. The unit says what to build; `docs/plans/software-factory.md` says why.
Never connected to bifrost before? Read `docs/agent-howto.md` first.

## 1. Flow
1. `ready_work` → `start_phase` → work only in the returned `worktree` and only on files in `touches` → commit →
   `request_review(summary, tests, cwd=<worktree>)` → `inbox` until the verdict → `ack`.
2. Never merge, push or force-push. The owner merges.
3. No AI attribution in commits (`Co-Authored-By`, "Generated with"). This wins over your client's default.
4. A file you need is outside `touches`: stop and tell the owner. Do not work around it.
5. The unit contradicts the code or the plan: report it with the evidence. Do not pick a side in silence.

## 2. Never touch a live queue
This repository manages its own queue with the code you are changing. State is found by the common git directory, so the
CLI run from your worktree opens the **live** database and would migrate it with unreviewed code.

- Any manual run of bifrost from a worktree sets a temporary database: `BIFROST_DB=<temporary file> bin/bifrost ...`.
- Tests use the `tmp_path` fixtures in `tests/conftest.py`.
- `extrator-calculos` is read only through a copy of its database, never the original.
- Tests never write to a real client configuration, to `~/.config` or to the Second Brain vault.

## 3. Gates
Run in the worktree, on the committed code, before `request_review`. All three must pass:

```bash
uv run --all-extras --with pytest-xdist python -m pytest -n auto -q
uv run --all-extras python -m pyright
uv run --all-extras ruff check bifrost tests
```

`main` passed all three on 2026-12-28 (1812 passed, 5 skipped). Paste the commands and the counts you saw into `tests`.
They do not depend on each other and can run at the same time.

- `--all-extras` is required: a new worktree has no `mcp` or `textual`, and the test run fails on import without them.
- A failed snapshot test leaves `snapshot_report.html` in the worktree. Delete it, or `request_review` refuses the dirty
  tree.

## 4. Code
- **Red test first.** See it fail for the right reason, then write the code. Cover refusal, concurrency and interruption,
  not only the happy path. Units that deliver only documents or measurements (factory-4a, factory-7) have no red test.
- The core uses the standard library only. No new dependency in `pyproject.toml`.
- Keep `bifrost/core.py` free of LLM calls and of imports from `mcp` and `bifrost.brain`.
- Limits come from `pyproject.toml` (complexity 10, 8 arguments, strict pyright). Fix the code; do not add a `noqa`.
- Schema changes only add columns, through `_migrate`. Opening an old database twice gives the same result, and the
  panel still reads a database that was not migrated. Only factory-0c also repairs stored values, as its unit says.
- Errors are `BifrostError` with a stable `code`. Existing codes, JSON keys and tool names are a contract: add, do not
  rename.
- Code, comments and documents are in English.

## 5. Porting from `origin/feat/pdr3392/communityIdeas` (factory-0a to 0e)
- Port the slice by hand. Do not merge the branch, and do not cherry-pick a commit that brings deferred features along.
- Read the final version of each function on the branch: later commits fix earlier ones.
- Bring the tests of the slice to the unit's new test file, and credit the source commits in your commit message.
- Read the code as a reviewer would. That it passed on the branch does not prove it is right here.

## 6. Documentation
Only factory-7 edits `README.md`: every unit doing it would make them wait for each other. List your new commands, config
keys, fields and error codes in the `summary` of `request_review`.

## 7. Skills
Each unit lists skills for the implementer and for the reviewer. Load them if your client has them; without them the
unit still holds. A skill never overrides the unit, these rules or `touches`.

## 8. Review
- The reviewer is another agent, preferably of another family, and did not write any round of the phase.
- Run the gates again at the reviewed head; do not trust the pasted output.
- Check each acceptance criterion against the code, and that its test fails without the change.
- Each finding has file, line, problem, expected and severity. Style alone is `MINOR`.
