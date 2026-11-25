+++
id = "bifrost-fix-units"
title = "Bug fixes as first-class units, with a red-then-green regression guard"
kind = "plan"
status = "draft"
owner = "raldney"
area = "fix"
created_at = 2026-11-18
updated_at = 2026-11-18
depends_on = []
+++

# Bug fixes as first-class units, with a red-then-green regression guard

## Goal
A bug fix goes through bifrost like any other work, with one extra rule enforced at the gate: the fix must come with a
regression test that **fails on the base** and **passes on the head**. A fix unit carries the bug report (how to
reproduce, expected, actual) and the regression command; `request_review` runs that command twice and refuses the review
unless the result is red on the base and green on the head. The reviewer receives the evidence already verified.

## Current state
- bifrost has no notion of "feature" or "bug": a unit (`ut-*.md`) becomes a phase, a phase is reviewed and merged.
  Fixes can already be written as ordinary plans and units, but nothing proves the fix.
- `request_review` already runs `[review_gate]` commands over the changed files (`core._run_gate`) and refuses on failure.
  `[merge] checks` run before a merge (`merge._checks`). Neither compares the base with the head.
- A phase has a `base_branch`, so a hotfix unit can already target `main` instead of the integration branch.
- Unit front matter is read by `bifrost/plan.py` through `frontmatter`; `bifrost docs check` validates fields by `kind`
  (`docscheck.KINDS`).
- Worktrees live in `.claude/worktrees/<branch>`; bifrost already creates and reuses them (`core._prepare_worktree`).

## Decisions taken
1. **A fix is a unit with a `[bug]` table**, not a new document kind: it keeps the plan → unit → phase flow, lanes,
   `touches`, review and merge unchanged. A plan may hold only fix units (a "fix plan").
2. **Unit fields** (TOML front matter):
   ```toml
   [bug]
   repro = "Open a payslip with zero working days; the total is NaN."
   expected = "Total is 0.00"
   actual = "Total is NaN"
   issue = "https://…"            # optional
   regression = "uv run pytest tests/test_payslip.py::test_zero_days -q"
   regression_files = ["tests/test_payslip.py"]   # optional; see decision 4
   # or, when no automated test is possible:
   # regression = "manual"
   # manual_reason = "Rendering bug only visible in the terminal emulator."
   ```
3. **The guard runs in `request_review`**, after the existing `[review_gate]`, only for phases with a `[bug]` table:
   - *Head*: run `regression` in the phase worktree at the reviewed head. Must exit 0.
   - *Base*: run the same command in a separate, bifrost-owned worktree at the merge base of `base_branch` and the head,
     with only the `regression_files` taken from the head (`git checkout <head> -- <files>`), so the new test exists but
     the fix does not. Must exit non-zero.
   - Both pass → the review is created with the evidence (commands, exit codes, last lines of output, base sha) stored
     on the review. Either fails → the request is refused with code `FIX_NOT_RED_ON_BASE` or `FIX_NOT_GREEN_ON_HEAD`.
4. **`regression_files`** defaults to the changed files of the phase that match `[fix] test_globs` in
   `.bifrost/config.toml` (default `["tests/**", "**/test_*.py", "**/*_test.py", "**/*.test.*", "**/*.spec.*"]`). If
   the set is empty, the guard refuses with `FIX_NO_REGRESSION_TEST`: a fix without a new or changed test is not proven.
5. **A red base must be a real failure, not a broken setup.** Optional `regression_fail_pattern` (a regex): when set, the
   base output must match it (e.g. `AssertionError|FAILED`). Without it, any non-zero exit counts, and the evidence
   shows the output so the reviewer can judge. `docs check` warns when a pytest/jest command has no pattern.
6. **`regression = "manual"`** skips the run, requires `manual_reason`, marks the review `manual-regression`, and makes
   the phase critical for merge (the owner's `--user-ok` is required). The escape hatch exists, and it is loud.
7. **Limits**: each run has `[fix] timeout_s` (default 600). The base worktree is `.claude/worktrees/_fix-<phase>`,
   reused across requests and removed when the phase is merged or abandoned.
8. **Authoring**: a skill `fix-plan` (in claude-tools) turns a bug report into a fix plan with units following this
   format: UT-1 reproduce + red test, UT-2 fix (depends on UT-1), optional UT-3 hardening. bifrost itself stays LLM-free.

## Out of scope
- Running the regression on every commit or in CI; the guard runs at `request_review`.
- Flaky-test detection beyond what the evidence shows.
- A `bifrost fix "title"` shortcut that creates a phase without a unit file (it would break "the plan is the queue").

## Units
Order: F1, then F2, then F3, then F4 and F5 in parallel, then F6.

| Unit | What it delivers | Depends on |
|---|---|---|
| F1 | `[bug]` fields read from units, stored on the phase (schema migration), shown in `phase_card` | none |
| F2 | `[fix]` config section and `regression_files` resolution | F1 |
| F3 | The red-then-green guard in `request_review`, evidence stored on the review | F1, F2 |
| F4 | `docs check` rules for fix units; `manual` escape makes the phase critical | F1 |
| F5 | Surfaces: CLI `status`/`pending`, MCP `ready_work`/`list_pending`, TUI queue and phase detail show the bug and the evidence | F3 |
| F6 | `fix-plan` skill and template in claude-tools; README section; end-to-end test on a temp repo | F3, F4 |

### F1: fields
- `plan.synchronize` reads `[bug]` (with Portuguese aliases if the project uses them: `[defeito]`, `reproduzir`,
  `esperado`, `obtido`, `regressao`) into a JSON column `bug` on `phases` (migration in `core._migrate`).
- Changing the `[bug]` table of a started phase follows the same rules as changing `touches` today.
- Tests: sync of a fix unit, an ordinary unit unchanged, an older database migrated.

### F2: config and files
- `[fix] test_globs`, `timeout_s`, validated like the other sections, unknown keys refused.
- `regression_files`: explicit list wins; otherwise changed files ∩ test_globs. Paths outside the repo refused.

### F3: the guard
- Red test first, on temp git repos: a correct fix is accepted with evidence; a fix whose test also passes on the base
  is refused `FIX_NOT_RED_ON_BASE`; a broken fix refused `FIX_NOT_GREEN_ON_HEAD`; no test file refused
  `FIX_NO_REGRESSION_TEST`; a base failure that does not match `regression_fail_pattern` refused; timeout reported.
- The base worktree never touches the phase worktree or the integration checkout; it is created detached and reset
  with `git checkout --force` and `git clean -fdx` before each run.
- Non-fix phases: behavior byte-identical (existing tests unchanged).

### F4: docs check and the manual escape
- A unit with `[bug]` requires `repro`, `expected`, `actual`, `regression`; `manual` requires `manual_reason`.
- A `manual` fix phase is treated as critical by the merge gate (`owner.merge_gate`).

### F5: surfaces
- `status`, `pending`, `phase_card`, MCP tools and the TUI show a `fix` marker, the repro, and for a review the evidence
  (base sha, both exit codes, output tails). The TUI's verdict table marks a verified fix.

### F6: authoring and docs
- Skill `fix-plan` in `~/Projects/claude-tools/skills/fix-plan/`, with a template; it asks for the repro, finds the
  likely test location, and writes the plan and units with `[bug]` filled.
- README: "Fixing a bug" section; one end-to-end test from `plan sync` to merge of a fix unit.

## Acceptance criteria for the plan
1. A fix unit whose test fails on the base and passes on the head gets a review with the evidence attached.
2. A test that already passes on the base is refused `FIX_NOT_RED_ON_BASE`; a failing head is refused
   `FIX_NOT_GREEN_ON_HEAD`; no test file is refused `FIX_NO_REGRESSION_TEST`.
3. Ordinary units behave exactly as before (the existing suite passes unchanged).
4. `regression = "manual"` needs `manual_reason`, and its merge needs `--user-ok`.
5. The TUI and `bifrost pending` show the bug and the verified evidence.
6. `uv run pytest -q`, `uv run pyright` (strict) and `uv run ruff check bifrost tests` pass.

## Risks and open decisions
- Running the test on the base can be slow (dependencies, builds). The bifrost-owned worktree is reused; projects with
  heavy setup may need a `[fix] base_setup` command later.
- "Red" can mean "broken environment". Decision 5 mitigates; the evidence makes it visible to the reviewer.
- A test that depends on files other than `regression_files` (fixtures, snapshots) may fail on the base for the wrong
  reason; `regression_files` lets the author include them.
- Same-user caveat as `--user-ok` (README §12): the guard stops mistakes and shortcuts, not a hostile local user.

## How to resume
1. Create the worktree: `git worktree add ../bifrost-fix -b feat/fix-units main`.
2. Read `core.request_review`, `core._run_gate`, `core._prepare_worktree`, `plan.synchronize`, `docscheck`.
3. Start with F1, red test first, and run `uv run pytest -q`, `uv run pyright` and `uv run ruff check bifrost tests`.
