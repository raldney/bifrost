+++
id = "bifrost-tui"
title = "Terminal UI to manage projects, agents and the execution queue"
kind = "plan"
status = "draft"
owner = "raldney"
area = "tui"
created_at = 2026-11-17
updated_at = 2026-11-17
depends_on = []
+++

# Terminal UI to manage projects, agents and the execution queue

## Goal
`bifrost tui` opens a full-screen terminal app that shows every bifrost project on the machine, its phase queue, reviews,
connected agents and the live event stream, and lets the owner act on them without leaving the terminal: from claiming a
review to merging a phase. It ships a Norse theme that follows the saga table in the README, and a neutral theme that can
replace it at any time.

## Current state
- One SQLite database per repository at `~/.local/state/bifrost/<name>-<hash>/state.db` (`core.state_path`), in WAL mode.
  Tables: `phases`, `edges`, `reviews`, `agents`, `events`. Projects can be discovered by listing that directory.
- The database does not store the repository path. It can be recovered from `phases.worktree`
  (`<repo>/.claude/worktrees/<branch>`) or `agents.cwd`, but neither is guaranteed.
- `core.open_db` creates the directory, runs the schema and migrations: it is a writer. Read-only access already exists in
  `connect.py` (`file:...?mode=ro`).
- The core has the read API the screens need: `status`, `list_pending`, `phase_card`, `blockers`, `inbox`, `stats`,
  `events_since`. Write actions: `claim_review`, `submit_review`, `grant_round`, `abandon`, `mark_merged`, `seed`.
- The owner's confirmation for critical actions is an `input()` prompt in `cli.py` that requires a TTY (`cli._interactive_terminal`,
  `cli._confirm_human_ok`). `bifrost merge` runs git checks before and after.
- The core has no runtime dependency; the MCP SDK is the optional `server` extra. `pyright` is strict.
- Sibling plan `bifrost-local-panel` (`docs/plans/local-panel.md`): a read-only web panel with project discovery (U2) and an
  `overview` reader (U4). Its rule "never create a database for an unknown repository" applies here too.

## Decisions taken
1. **Framework: Textual**, as the optional extra `tui` (`uv sync --extra tui`). The core stays without dependencies;
   `bifrost tui` without the extra prints the install command and exits with status 1.
2. **Full control without leaving the TUI**, in two levels:
   - *Reversible actions* run in-process through the core, with a one-key confirmation: `claim`, `grant_round`, `ack`,
     `plan sync`.
   - *Critical actions* (`merge`, `abandon`, `submit` with `--user-ok`) also run in-process, in a worker, through the same
     core functions the CLI calls (`merge.prepare`, `merge.merge_phase`, `core.abandon`, `core.submit_review`). The
     owner's go-ahead comes from a TUI modal instead of `input()`: `cli._confirm_human_ok` is split into the checks
     (review exists, interactive terminal) and an injectable `confirm(question) -> bool`; the CLI passes a prompt, the TUI
     passes the modal. The git checks stay in the core, untouched. Progress and the result (or the core's error) appear
     in an output pane; the TUI never exits.
   - Fallbacks, in order: inside tmux (`$TMUX`), `tmux display-popup -E '<bifrost command>'` runs the real CLI in a popup
     over the TUI; otherwise `App.suspend()` runs it in the terminal and resumes. Both are used only if the in-process path
     is unavailable for an action.
   - No embedded terminal emulator (`textual-terminal`/`pyte`): experimental, weak with colors, resize and keys, and two
     fragile dependencies under strict `pyright`.
3. **Reading never writes.** The TUI opens each database with `mode=ro` and never calls `open_db` to read. A project
   without a database is shown as "not initialized" and gets no database.
4. **Live data by polling** `events_since` every 1 s (configurable), in a worker. A burst of events causes one reload,
   not one per event.
5. **Themes are data.** `nordic` (default) and `neutral`, as Textual `Theme` objects plus a label table. `nordic` uses the
   saga names with the technical name beside them (`Norns · queue`); `neutral` uses the technical names only. Switching:
   `[tui] theme` in the user config, `--theme`, and the `t` key at runtime. `NO_COLOR` or `TERM=dumb` force `neutral` and
   ASCII glyphs.
6. **Shared reader.** Project discovery and the read model live in `bifrost/overview.py`, used by the TUI and by the panel
   (`bifrost-local-panel` U2/U4). Whichever plan lands first writes it; the other reuses it.
7. UI text in English, like the rest of bifrost.

## Layout

Wide (≥ 100 columns): projects on the left, the selected project's tabs on the right, the event stream at the bottom.

```text
ᛒ bifrost · sindipay                                     3 agents · 2 pending reviews
┌ Realms · projects ─┐ Norns·queue  Thing·reviews  Watch·agents  Runes·memory
│ ▸ sindipay      ●2 │ ID        PHASE                LANE   STATUS        AGENT
│   extrator-calc  ○ │ p-031     auth: refresh token  api    ◐ in review   gemini-1
│   ponte          ○ │ p-032     queue: lease renew   core   ● working     codex-1
│                    │ p-033     docs: quickstart     docs   ○ ready
│                    │ p-029     ui: empty states     web    ✓ merged
│                    │
├ Gjallarhorn · events ─────────────────────────────────────────────────────────
│ 14:02 claude-1 claimed review 41 (p-031)   14:01 gemini-1 requested review 41
└───────────────────────────────────────────────────────────────────────────────
 enter open  c claim  g grant  m merge  a abandon  s sync  t theme  ? help  q quit
```

Floor (60 columns): one pane at a time. The project list becomes a picker (`p`), tabs stay, the event stream becomes a
tab, and the STATUS column shows only the glyph.

```text
bifrost · sindipay                       3 ag · 2 rev
Queue  Reviews  Agents  Events  Memory
ID     PHASE                     ST AGENT
p-031  auth: refresh token       ◐  gemini-1
p-032  queue: lease renew        ●  codex-1
p-033  docs: quickstart          ○
enter open  c claim  m merge  p project  ? help
```

Below 60×16 the app shows "terminal too small (needs 60×16)" and nothing else.

Status glyphs always come with a word in the detail view and in the neutral theme; ASCII fallback: `o`, `*`, `~`, `+`, `x`.

## Out of scope
- Writing to the plan files (`ut-*.md`) or editing a phase from the TUI.
- Remote projects: only the databases on this machine (`bifrost sync` remains the way to bring state from another machine).
- Mouse-only interactions; every action has a key.
- Replacing the web panel of `bifrost-local-panel`.

## Units
Order: T1, then T2, then T3 and T4 in parallel, then T5, then T6, and T7 last.

| Unit | What it delivers | Depends on |
|---|---|---|
| T1 | `bifrost/overview.py`: project discovery and read-only read model | none |
| T2 | `bifrost tui` skeleton, `tui` extra, themes and label table | T1 |
| T3 | Screens: projects, queue, reviews, agents, memory, phase detail | T2 |
| T4 | Live refresh by event polling in a worker | T2 |
| T5 | Reversible actions in-process (`claim`, `grant_round`, `ack`, `plan sync`) | T3 |
| T6 | Critical actions through suspend + CLI (`merge`, `abandon`, `submit --user-ok`) | T3, T4 |
| T7 | Resilience, docs and the full verification checklist | T1 to T6 |

### T1: discovery and read model
- `discover()` lists `~/.local/state/bifrost/*/state.db`; for each project it recovers the repository path from
  `phases.worktree` or `agents.cwd`, and marks it "path unknown" otherwise (actions that need git are then disabled).
- An optional registry `~/.config/bifrost/projects.toml` can name a project's path and add projects without a database.
- Every read opens `file:<db>?mode=ro`; an older database without a table or column is not an error.
- Pure functions returning dataclasses; no Textual import. Tests with a temporary database and a `:memory:` fixture.

### T2: skeleton and themes
- `bifrost/tui/` package: `app.py` (App), `themes.py` (two `Theme` objects and the label table), `tui.tcss` using only
  theme variables (`$primary`, `$error`…), never literal colors.
- `bifrost tui [--theme nordic|neutral] [--project NAME]`; not a TTY → message and exit 1.
- Test: with `NO_COLOR=1` the theme is `neutral` and no rune glyph appears in any frame.

### T3: screens
- Queue: `DataTable` with the phases from `core.status`, sorted by priority, filter with `/`.
- Reviews: `list_pending` plus the latest verdicts; findings by severity in the detail view.
- Agents: open sessions, `last_seen` age, the phase each one holds.
- Phase detail: `phase_card`, blockers, touches, last review, as a pushed screen (`esc` returns).
- Designed states for each: loading, empty ("no phases yet: run `bifrost plan sync`"), error, project without a database.

### T4: live refresh
- A worker polls `events_since(last_id)` every second and posts one message per batch; the UI reloads only the affected
  tab. Timestamps of "last seen" refresh on a 5 s tick.
- Test with Pilot: insert an event into the database, advance, assert the row changed.

### T5: reversible actions
- Run in a worker through the core with a write connection (`open_db`), each after a one-key confirmation that shows the
  exact effect. Errors from the core appear as a notification with the core's message; the UI stays up.
- Each action has a test that drives the key sequence and asserts the database state.

### T6: critical actions
- Refactor first, red test first: `cli._confirm_human_ok` becomes checks plus an injectable `confirm` callable; the CLI
  behavior and its messages stay byte-identical (existing tests must pass unchanged).
- `m`, `a` and the `--user-ok` submit open a modal that shows the phase, the review, the target branch and the exact
  equivalent CLI command; `y` runs the core function in a worker, `n`/`esc` cancels with nothing stored.
- An output pane shows the steps and the final result or the core's error (`MERGE_CONFLICT`, `MERGE_NEEDS_OWNER`…), then
  the data reloads.
- Disabled (with the reason in the footer) when the repository path is unknown.
- Fallbacks: tmux popup, then `App.suspend()`, each tested by the command line it builds.
- Tests with Pilot: confirm → database shows the phase merged (against a temporary git repository); cancel → nothing
  changed; a core error → shown in the pane, app still running.

### T7: resilience and docs
- Resize, too-small state, terminal restored after an exception in a worker, `Ctrl+Z` suspend and resume.
- Snapshot tests (`pytest-textual-snapshot`) at 100×30, 80×24 and 60×16, in both themes.
- README section "Terminal UI" with the keys, the themes, `NO_COLOR` and the install command.

## Acceptance criteria for the plan
1. `bifrost tui` lists every project in `~/.local/state/bifrost/` and creates no new database or directory there.
2. The queue, reviews and agents tabs match `bifrost status`, `bifrost pending` and `bifrost agents` for the same project.
3. A new event shows up in the TUI within 2 s without a keypress.
4. `merge` from the TUI asks in a modal, runs the same core checks as `bifrost merge`, and shows the phase as merged
   without leaving the TUI; a refused merge shows the core's error and changes nothing.
5. `t` switches between `nordic` and `neutral` at runtime; with `NO_COLOR=1` only `neutral` is used, without runes.
6. At 60×16 every action is still reachable; below it, the too-small message appears.
7. `uv run pytest -q`, `uv run pyright` (strict) and `uv run ruff check bifrost tests` pass.

## Risks and open decisions
- The go-ahead rule (`--user-ok` needs a person at an interactive terminal) now also accepts the TUI modal. The TUI itself
  refuses to start without a TTY, so an agent shell still cannot reach it; the README §10 caveat (not a boundary against
  the same system user) stays true and must mention the TUI.
- The `[merge] checks` commands run with `capture_output` (`merge._run_command`); streaming their output to the pane line
  by line needs a callback in `merge._checks`. Until then the pane shows it when each command ends.
- The repository path is inferred. A column or meta table that stores it at `init` would remove the guess; that is a schema
  change and is left for a later decision.
- `pyright` strict with Textual: some Textual APIs return `Any`; we may need local `cast` or a stub-only exclusion for
  `bifrost/tui/`.
- Writes from the TUI compete with the MCP servers for the database; `open_db` uses a 10 s timeout, which should be enough,
  but T5 must test a busy database.
- Shared `bifrost/overview.py` with `bifrost-local-panel`: serialize the work on that file between the two plans.

## How to resume
1. Create the worktree: `git worktree add ../bifrost-tui -b feat/tui main`.
2. Read `bifrost/core.py` (`status`, `list_pending`, `events_since`) and `bifrost/connect.py` (`_db`, read-only open).
3. Start with T1, red test first, and run `uv run pytest -q`, `uv run pyright` and `uv run ruff check bifrost tests`.
