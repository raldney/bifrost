+++
id = "bifrost-local-panel"
title = "Local panel of plans, specs and phases inside bifrost"
kind = "plan"
status = "draft"
owner = "raldney"
area = "panel"
created_at = 2026-11-04
updated_at = 2026-11-04
depends_on = []
+++

# Local panel of plans, specs and phases inside bifrost

## Goal
Bring the panel that tracks plans, specs and phases into bifrost, as an optional feature that runs **only on the user's
machine**: `bifrost panel` starts the panel, and an MCP tool can launch it on demand. The panel shows the progress of
several projects and reflects the real state of the plans.

## Current state
- The panel exists as a separate project, in `~/Projects/painel-projetos` (a local git repository, no remote): 2,208 lines
  of Python in `painel/` (`casa`, `config`, `leitura`, `montagem`, `paginas`, `projeto`, `servidor`), `painel.css` and
  `painel.js` in `painel/static/`, and 64 tests that pass. Standard library only; listens on `127.0.0.1` only; read-only.
- It reads each project's state through `bifrost state export` in a subprocess. In a repository bifrost does not know,
  that command **creates an empty database** in `~/.local/state/bifrost/`.
- It has three levels per project, each with a badge: `bifrost (live database)` or `bifrost (stale file)`, `documents only`
  and `git only`. The overview gathers all projects. It reconciles phases merged in git that bifrost did not record.
- Project discovery (`descobrir`) lists only repositories with `.bifrost/`,
  `docs/plans` or `docs/specs`. Projects are configured by hand in `projetos.toml`, which is kept out of git.
- bifrost's `main` already has the state sync with S3 (`bifrost sync`) and `bifrost docs check`, with the key normalizer in
  `bifrost/frontmatter.py` (`normalizar` and `separar`). The bifrost core has no runtime dependency; only the `server` extra
  brings the MCP SDK. bifrost's `pyright` is strict.
- There is one MCP server per client session (Claude Code and Antigravity at the same time make two processes).
- A sibling plan exists, `bifrost-native-messages` (`docs/plans/native-messages.md`), which brings the `messages` table into
  `state.db`. The panel and the overview will read it.

## Decisions taken
1. **No hosting.** The panel runs locally, on the user's machine, on `127.0.0.1`.
2. **Read-only.** The page never runs a command that writes. For `merge`, `plan sync`, `abandon`, `sync push` and
   `state import`, it shows the exact command with a copy button, and the owner runs it in the terminal. `merge` requires an
   interactive terminal and the owner's confirmation, and the page cannot bypass that.
3. **One panel process per machine**, controlled by a PID file. Always stop it through the stored PID, never by `pkill`.
4. **The MCP only launches the panel and queries data.** There is no HTTP server inside the MCP process.
5. **Messages are read, never written, by the panel.** The page shows pending messages and the exact command (`bifrost
   answer`, `bifrost authorize`) with a copy button. Message bodies are escaped.

## Out of scope
- Hosting the panel or exposing it outside `127.0.0.1`.
- Write actions from the page (`merge`, `abandon`, `state import`, `sync pull --force`).
- Authentication and multiple users.
- Replying to, authorizing or acking messages from the page.

## Units
Order: U1, then U2 and U3, then U4, then U5, then U7 (once M1 and M3 of the messages plan are ready), and U6 last.

| Unit | What it delivers | Depends on |
|---|---|---|
| U1 | Panel absorbed into bifrost as `bifrost panel` | none |
| U2 | Better project discovery and registration | U1 |
| U3 | Panel reads the canonical keys and shows the `docs check` warnings | U1 |
| U4 | Read-only MCP tools: `overview` and `docs_check` | U1 |
| U5 | MCP tools `open_panel` and `stop_panel` | U1, U4 |
| U6 | Verification of what the panel has not yet been checked for | U1 to U5 and U7 |
| U7 | Panel and `overview` show pending messages, age of the oldest and the link to a phase or review | U1, U4, M1 and M3 of `bifrost-native-messages` |

### U1: absorb the panel into bifrost
- Code in `bifrost/panel/`, with `bifrost panel [--open] [--port N]`. No new runtime dependency.
- Reads bifrost's database in read-only mode through the core, with no subprocess, and uses `frontmatter.normalizar` instead
  of a copy of the parser.
- `pyright` strict with 0 errors, `ruff` clean, and the 64 tests ported plus the new ones.
- The database reader never assumes the set of tables: the absence of `messages` is not an error (an older bifrost database).
- HTML with no external resource (no `http://` or `https://` in `src`, `href`, `@import` or `url()`).
- The UI is in Portuguese; the bifrost README, in English, gets the panel section.

### U2: discovery and registration
- Recognize documentation in `docs/*.md` and `CLAUDE.md`, accept more than one search root, and list on the home page the
  projects detected and not yet tracked.
- **Never create a database in a repository without `.bifrost/`**: open the database read-only and treat its absence as
  "no bifrost".

### U3: canonical keys and warnings
- Read `owner`, `updated_at`, `kind` and `status` of the plans and show the declared `status`, the owner and the age.
- Show, per plan, the `bifrost docs check` warnings grouped by rule.

### U4: read-only MCP query tools
- `overview`: consolidated state of all registered projects. `docs_check`: the result of `docs check` for a path.
- Read-only, with tests. None writes to the database, to a file or to git.
- `overview` reserves the key `messages` per project; until U7 it is empty or absent, without an error.

### U5: launch and stop the panel through MCP
- `open_panel` is idempotent: if the panel already answers, it returns the URL; otherwise it starts `bifrost panel` detached
  and returns the URL and the PID. `stop_panel` stops it through the stored PID.
- A single instance, guarded by a PID file and a port check.
- Lifecycle test: does the panel process survive the end of the MCP client? Record the decision.

### U6: pending verification
Check, in a real browser window: the project selector, the graph interaction, the copy buttons, light theme, persistence of
filters and tab between projects, the 30 s reload with the state restored, the Timeline at 390 px, the targets `make servir`,
`make descobrir` and `make test`, and the messages badge with 0, 1 and many pending.

### U7: messages in the panel
Pending badge per project; age of the oldest unread message; link to the phase and the review; active authorizations; body
in the detail view, with escaped HTML; a reply command with a copy button. Test: a body with `<script>` appears escaped; a
project without `.bifrost/` does not create a database.

## Acceptance criteria for the plan
1. `bifrost panel --open` opens the panel with every project in the registry, each with the badge of the correct source.
2. A project without `.bifrost/` appears as "documents only" or "git only" and **does not** create a database in
   `~/.local/state/bifrost/`.
3. The plans show `status`, owner and age, and the `docs check` warnings.
4. The tools `overview`, `docs_check`, `open_panel` and `stop_panel` respond in Claude Code and in Antigravity.
5. Stopping the panel through the tool leaves no orphan process and does not use `pkill`.
6. With an unread message, the panel shows the badge, the age and the link; the body appears escaped.

## Risks and open decisions
- Where the project registry lives: per user (`~/.config/bifrost/`) or per repository (`.bifrost/config.toml`)?
- Default port: 8765 may collide with another local service; decide how to detect it and how to warn.
- If the panel process survives the MCP client, it needs a clear way to be stopped.
- bifrost is documented in English and the panel in Portuguese; decide whether the UI follows the translation branch.
- Whether Antigravity can call bifrost's MCP tools the same way Claude Code does.
- Repository key by name: two projects with the same name in different organizations may collide.
- File conflicts with `bifrost-native-messages` in `bifrost/cli.py` and `bifrost/server.py`: serialize per file, not per plan.

## How to resume
1. Create the worktree: `git worktree add ../bifrost-panel -b feat/panel main` (from bifrost).
2. Read the starting code in `~/Projects/painel-projetos/painel/` and the tests in `tests/`.
3. Start with U1, red test first, and run `uv run pytest -q`, `uv run pyright` and `uv run ruff check bifrost tests`.
